"""HTTP client and strict in-memory cookie handling for Roblox APIs."""

from __future__ import annotations

import os
import random
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import requests

from scrubber.models import AccountInfo

COOKIE_PREFIX_REGEX = re.compile(r"_\|WARNING:-DO-NOT-SHARE-THIS")
COOKIE_TOKEN_REGEX = re.compile(r"_\|WARNING:-DO-NOT-SHARE-THIS[^\s\"'`<>]+")

_EXCLUDED_TXT_FILES = frozenset({
    "support_removal_request.txt",
    "cookies.example.txt",
    "requirements.txt",
})
_WRITE_METHODS = frozenset({"POST", "PATCH", "PUT", "DELETE"})
_CHALLENGE_HEADERS = (
    "rblx-challenge-id",
    "rblx-challenge-type",
    "rblx-challenge-metadata",
)
_CHALLENGE_BODY_MARKERS = ("blocksession", "twostepverification", "challenge")
_SENSITIVE_HEADERS = frozenset({"cookie", "set-cookie"})


def redact_cookies(text: str) -> str:
    """Redact any Roblox security token occurrences from diagnostic strings."""
    if not text:
        return text
    return COOKIE_TOKEN_REGEX.sub("[REDACTED_COOKIE]", text)


def find_cookie_file(workspace_dir: Path | str) -> Path:
    """Locate the workspace .txt file containing Roblox security cookies.

    Scans root ``*.txt`` files (excluding ``support_removal_request.txt``) in memory
    without logging or retaining file contents.
    """
    root = Path(workspace_dir)
    if not root.is_dir():
        raise FileNotFoundError(f"Workspace directory does not exist: {root}")

    candidates = sorted(root.glob("*.txt"), key=lambda p: (0 if p.name.lower() == "cookies.txt" else 1, p.name.lower()))
    for candidate in candidates:
        if not candidate.is_file():
            continue
        if candidate.name.lower() in _EXCLUDED_TXT_FILES:
            continue
        try:
            content = candidate.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        has_cookie = bool(COOKIE_PREFIX_REGEX.search(content))
        del content
        if has_cookie:
            return candidate

    raise FileNotFoundError("No cookie .txt file containing Roblox security tokens was found.")


def extract_cookies_from_file(cookie_path: Path | str) -> list[str]:
    """Extract unique .ROBLOSECURITY tokens strictly in memory.

    Supports raw lines, labeled lines, quoted strings, JSON, and key=value formats.
    """
    path = Path(cookie_path)
    content = path.read_text(encoding="utf-8", errors="ignore")
    tokens: list[str] = []
    seen: set[str] = set()
    try:
        for match in COOKIE_TOKEN_REGEX.finditer(content):
            token = match.group(0).rstrip(",;")
            if token and token not in seen:
                seen.add(token)
                tokens.append(token)
    finally:
        del content
    return tokens


def secure_delete_cookie_file(cookie_path: Path | str) -> bool:
    """Overwrite file bytes with zeros, fsync, and unlink the cookie file."""
    path = Path(cookie_path)
    if not path.exists():
        return True

    size = path.stat().st_size
    with open(path, "r+b") as fh:
        if size > 0:
            fh.seek(0)
            fh.write(b"\x00" * size)
        fh.flush()
        os.fsync(fh.fileno())
    os.unlink(path)
    return not path.exists()


@dataclass
class ApiResponse:
    """Normalized HTTP response wrapper for Roblox API calls."""

    ok: bool
    status: int
    data: Any = None
    error: str = ""
    blocked_challenge: bool = False
    headers: dict[str, str] = field(default_factory=dict)


def _sanitize_headers(raw_headers: Any) -> dict[str, str]:
    sanitized: dict[str, str] = {}
    if not raw_headers:
        return sanitized
    for key, value in raw_headers.items():
        if str(key).lower() in _SENSITIVE_HEADERS:
            continue
        sanitized[str(key)] = redact_cookies(str(value))
    return sanitized


def _extract_error_message(data: Any, fallback_text: str) -> str:
    if isinstance(data, dict):
        errors = data.get("errors")
        if isinstance(errors, list) and errors:
            parts: list[str] = []
            for err in errors:
                if isinstance(err, dict):
                    code = err.get("code")
                    msg = err.get("message") or err.get("userFacingMessage") or ""
                    parts.append(f"[{code}] {msg}".strip() if code is not None else str(msg))
                else:
                    parts.append(str(err))
            return redact_cookies("; ".join(p for p in parts if p))
        for key in ("message", "error", "errorMessage", "detail"):
            if data.get(key):
                return redact_cookies(str(data[key]))
    return redact_cookies(fallback_text[:500])


def _is_challenge_response(status: int, headers_lower: dict[str, str], data: Any, body_text: str) -> bool:
    if any(h in headers_lower for h in _CHALLENGE_HEADERS):
        return True
    if status >= 400:
        haystack = ""
        if data is not None:
            haystack = str(data).lower()
        elif body_text:
            haystack = body_text.lower()
        if any(marker in haystack for marker in _CHALLENGE_BODY_MARKERS):
            return True
    return False


class RobloxClient:
    """Session-backed Roblox HTTP client with CSRF refresh, pacing, and backoff."""

    def __init__(
        self,
        cookie: str,
        *,
        read_delay: float = 0.15,
        write_delay: float = 0.35,
        max_retries: int = 4,
        timeout: float = 30.0,
        session: requests.Session | None = None,
    ) -> None:
        self._session = session if session is not None else requests.Session()
        self._session.headers.setdefault(
            "User-Agent",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        )
        self._session.headers.setdefault("Accept", "application/json")
        self._session.cookies.set(".ROBLOSECURITY", cookie, domain=".roblox.com", path="/")
        self._csrf_token: str | None = None
        self._read_delay = read_delay
        self._write_delay = write_delay
        self._max_retries = max_retries
        self._timeout = timeout
        self._last_request_ts: float = 0.0
        self.user_id: int | None = None

    def __repr__(self) -> str:
        return f"<RobloxClient user_id={self.user_id!r}>"

    def __str__(self) -> str:
        return self.__repr__()

    def _pace(self, method: str) -> None:
        delay = self._write_delay if method in _WRITE_METHODS else self._read_delay
        if delay <= 0 or self._last_request_ts <= 0:
            self._last_request_ts = time.monotonic()
            return
        elapsed = time.monotonic() - self._last_request_ts
        if elapsed < delay:
            time.sleep(delay - elapsed)
        self._last_request_ts = time.monotonic()

    def _backoff_sleep(
        self,
        attempt: int,
        retry_after_header: str | None = None,
        *,
        status: int | None = None,
        url: str = "",
    ) -> None:
        sleep_sec: float | None = None
        if retry_after_header:
            try:
                wait = float(retry_after_header)
                if wait > 0:
                    sleep_sec = min(wait, 120.0)
            except ValueError:
                pass
        if sleep_sec is None:
            base = 1.0 * (2 ** attempt)
            jitter = random.uniform(0.05, 0.5)
            sleep_sec = min(base + jitter, 60.0)

        parsed = urlsplit(url) if url else None
        target = f"{parsed.netloc}{parsed.path}" if parsed and (parsed.netloc or parsed.path) else "unknown"
        status_label = str(status) if status is not None else "ERR"
        print(f"  [backoff] HTTP {status_label} on {target}, sleeping {sleep_sec:.1f}s", flush=True)
        time.sleep(sleep_sec)

    def request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | list[tuple[str, Any]] | None = None,
        json: Any = None,
        data: Any = None,
        files: Any = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> ApiResponse:
        """Execute an HTTP request with CSRF handling, pacing, backoff, and challenge checks."""
        verb = method.upper()
        req_timeout = self._timeout if timeout is None else timeout
        csrf_retried = False
        attempt = 0

        while True:
            self._pace(verb)
            req_headers = dict(headers) if headers else {}
            if verb in _WRITE_METHODS and self._csrf_token and "x-csrf-token" not in {
                k.lower() for k in req_headers
            }:
                req_headers["x-csrf-token"] = self._csrf_token

            try:
                resp = self._session.request(
                    method=verb,
                    url=url,
                    params=params,
                    json=json,
                    data=data,
                    files=files,
                    headers=req_headers,
                    timeout=req_timeout,
                )
            except requests.RequestException as exc:
                if attempt < self._max_retries:
                    self._backoff_sleep(attempt, status=0, url=url)
                    attempt += 1
                    continue
                return ApiResponse(
                    ok=False,
                    status=0,
                    data=None,
                    error=redact_cookies(str(exc)),
                    blocked_challenge=False,
                    headers={},
                )

            headers_lower = {str(k).lower(): str(v) for k, v in resp.headers.items()}
            if "x-csrf-token" in headers_lower and headers_lower["x-csrf-token"]:
                self._csrf_token = headers_lower["x-csrf-token"]

            sanitized_headers = _sanitize_headers(resp.headers)

            parsed_data: Any = None
            raw_text = resp.text or ""
            if raw_text.strip():
                try:
                    parsed_data = resp.json()
                except ValueError:
                    parsed_data = None

            if _is_challenge_response(resp.status_code, headers_lower, parsed_data, raw_text):
                err_msg = _extract_error_message(parsed_data, raw_text) or "Challenge or 2FA required"
                return ApiResponse(
                    ok=False,
                    status=resp.status_code,
                    data=parsed_data,
                    error=err_msg,
                    blocked_challenge=True,
                    headers=sanitized_headers,
                )

            if resp.status_code == 403 and "x-csrf-token" in headers_lower and not csrf_retried:
                csrf_retried = True
                continue

            if resp.status_code == 429 or 500 <= resp.status_code < 600:
                if attempt < self._max_retries:
                    self._backoff_sleep(
                        attempt,
                        headers_lower.get("retry-after"),
                        status=resp.status_code,
                        url=url,
                    )
                    attempt += 1
                    continue

            ok = 200 <= resp.status_code < 300
            err_msg = "" if ok else (_extract_error_message(parsed_data, raw_text) or f"HTTP {resp.status_code}")
            return ApiResponse(
                ok=ok,
                status=resp.status_code,
                data=parsed_data,
                error=err_msg,
                blocked_challenge=False,
                headers=sanitized_headers,
            )

    def get(self, url: str, **kwargs: Any) -> ApiResponse:
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> ApiResponse:
        return self.request("POST", url, **kwargs)

    def patch(self, url: str, **kwargs: Any) -> ApiResponse:
        return self.request("PATCH", url, **kwargs)

    def put(self, url: str, **kwargs: Any) -> ApiResponse:
        return self.request("PUT", url, **kwargs)

    def delete(self, url: str, **kwargs: Any) -> ApiResponse:
        return self.request("DELETE", url, **kwargs)

    def get_authenticated_user(self) -> AccountInfo | None:
        """Return AccountInfo for the authenticated cookie, or None if invalid/blocked."""
        resp = self.get("https://users.roblox.com/v1/users/authenticated")
        if not resp.ok or not isinstance(resp.data, dict):
            return None
        user_id = resp.data.get("id")
        if user_id is None:
            return None
        self.user_id = int(user_id)
        return AccountInfo(
            user_id=self.user_id,
            username=str(resp.data.get("name") or ""),
            display_name=str(resp.data.get("displayName") or ""),
        )
