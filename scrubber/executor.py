"""State persistence and ordered live cleanup execution engine."""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any

from scrubber.client import ApiResponse, RobloxClient, redact_cookies
from scrubber.models import (
    ACTION_ALREADY_ARCHIVED,
    ACTION_CLEAN_IMMEDIATELY,
    ACTION_KEEP,
    ACTION_MANUAL_VISUAL_REVIEW,
    ACTION_PROTECTED_SKIP,
    AccountInfo,
    AssetRecord,
    ClassificationResult,
    GroupInfo,
    UniverseRecord,
)

STATUS_ARCHIVED_MARKETPLACE = "ARCHIVED_MARKETPLACE"
STATUS_OFFSALE_WIPED_PENDING_180D = "OFFSALE_WIPED_PENDING_180D"
STATUS_ARCHIVED_DEV_ASSET = "ARCHIVED_DEV_ASSET"
STATUS_PRIVATED_WIPED = "PRIVATED_WIPED"
STATUS_WIPED_BLOCKED_ARCHIVE = "WIPED_BLOCKED_ARCHIVE"
STATUS_BLOCKED_CHALLENGE = "BLOCKED_CHALLENGE"
STATUS_PROTECTED_SKIP = "PROTECTED_SKIP"
STATUS_ALREADY_ARCHIVED = "ALREADY_ARCHIVED"
STATUS_MANUAL_VISUAL_REVIEW = "MANUAL_VISUAL_REVIEW"
STATUS_GROUP_CLEANED = "GROUP_CLEANED"
STATUS_DRY_RUN_PREVIEW = "DRY_RUN_PREVIEW"
STATUS_FAILED = "FAILED"
STATUS_KEEP = "KEEP"

TERMINAL_STATUSES = frozenset({
    STATUS_ARCHIVED_MARKETPLACE,
    STATUS_OFFSALE_WIPED_PENDING_180D,
    STATUS_ARCHIVED_DEV_ASSET,
    STATUS_PRIVATED_WIPED,
    STATUS_WIPED_BLOCKED_ARCHIVE,
    STATUS_PROTECTED_SKIP,
    STATUS_ALREADY_ARCHIVED,
    STATUS_MANUAL_VISUAL_REVIEW,
    STATUS_GROUP_CLEANED,
    STATUS_KEEP,
})

CLASSIC_AND_AVATAR_CATEGORIES = frozenset({"classic_clothing", "avatar_item"})
CLASSIC_AND_AVATAR_TYPE_IDS = frozenset({
    2,   # T-Shirt
    8,   # Hat
    11,  # Shirt
    12,  # Pants
    17,  # Head
    18,  # Face
    19,  # Gear
    27,  # Torso
    28,  # RightArm
    29,  # LeftArm
    30,  # LeftLeg
    31,  # RightLeg
    32,  # Package
    41,  # HairAccessory
    42,  # FaceAccessory
    43,  # NeckAccessory
    44,  # ShoulderAccessory
    45,  # FrontAccessory
    46,  # BackAccessory
    47,  # WaistAccessory
    64,  # TShirtAccessory
    65,  # ShirtAccessory
    66,  # PantsAccessory
    67,  # JacketAccessory
    68,  # SweaterAccessory
    69,  # ShortsAccessory
    70,  # LeftShoeAccessory
    71,  # RightShoeAccessory
    72,  # DressSkirtAccessory
})

_FALLBACK_HTTP_STATUSES = frozenset({404, 405, 501})
_AGE_LOCK_REGEX = re.compile(
    r"\b(180|age|days|cooldown|too recent|cannot be delisted yet|cannot delist|not eligible)\b",
    re.IGNORECASE,
)
_LEGACY_ARCHIVE_BLOCK_MARKERS = (
    "cannot be archived",
    "cannot archive",
    "not archivable",
    "in use",
    "legacy",
    "moderation",
    "permission",
    "asset type",
    "unable to archive",
    "failed to archive",
)


def _empty_state() -> dict[str, dict[str, Any]]:
    return {
        "accounts": {},
        "groups": {},
        "assets": {},
        "universes": {},
        "badges": {},
        "gamepasses": {},
        "visual_review_items": {},
        "support_removal_items": {},
    }


def _asset_support_url(asset: AssetRecord) -> str:
    if asset.category in CLASSIC_AND_AVATAR_CATEGORIES or asset.asset_type_id in CLASSIC_AND_AVATAR_TYPE_IDS:
        return f"https://www.roblox.com/catalog/{asset.asset_id}"
    return f"https://create.roblox.com/store/asset/{asset.asset_id}"


def _looks_like_age_lock(resp: ApiResponse) -> bool:
    if resp.status >= 500 or not resp.error:
        return False
    return bool(_AGE_LOCK_REGEX.search(resp.error))


def _looks_like_archive_blocked(resp: ApiResponse) -> bool:
    if resp.status in (400, 403, 409, 422):
        return True
    if resp.status >= 500 or not resp.error:
        return False
    text = resp.error.lower()
    return any(marker in text for marker in _LEGACY_ARCHIVE_BLOCK_MARKERS)


class StateStore:
    """Atomic JSON persistence for cleanup progress; never stores cookies or tokens."""

    def __init__(self, path: Path | str | None = "cleanup_state.json") -> None:
        self.path: Path | None = Path(path) if path is not None else None
        self._migrated_on_load = False
        self.data: dict[str, dict[str, Any]] = self.load()
        if self._migrated_on_load:
            self.save()
            self._migrated_on_load = False

    def load(self) -> dict[str, dict[str, Any]]:
        state = _empty_state()
        if self.path is None or not self.path.exists():
            return state
        try:
            raw = self.path.read_text(encoding="utf-8")
            loaded = json.loads(raw) if raw.strip() else {}
        except (OSError, ValueError):
            return state

        if isinstance(loaded, dict):
            for key in state:
                bucket = loaded.get(key)
                if isinstance(bucket, dict):
                    state[key] = bucket

        # Downgrade prior entries where metadata scrub failed so resume retries them
        downgraded_ids: list[str] = []
        for aid, entry in state["assets"].items():
            if (
                isinstance(entry, dict)
                and entry.get("status") in (STATUS_WIPED_BLOCKED_ARCHIVE, STATUS_OFFSALE_WIPED_PENDING_180D)
                and "metadata scrub:" in str(entry.get("error") or "")
            ):
                entry["status"] = STATUS_FAILED
                downgraded_ids.append(aid)
        if downgraded_ids:
            for aid in downgraded_ids:
                state["support_removal_items"].pop(aid, None)
            self._migrated_on_load = True

        return state

    def save(self) -> None:
        """Atomically persist state JSON to disk with cookie-leak defense-in-depth."""
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self.data, indent=2, sort_keys=True, ensure_ascii=False)
        sanitized = redact_cookies(payload)
        if "_|WARNING:-DO-NOT-SHARE-THIS" in sanitized:
            raise ValueError("Refusing to persist state containing a Roblox security token.")

        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{self.path.stem}_",
            suffix=".tmp",
            dir=str(self.path.parent),
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(sanitized)
                fh.flush()
                os.fsync(fh.fileno())
            for attempt in range(8):
                try:
                    os.replace(tmp_path, self.path)
                    break
                except PermissionError:
                    if attempt == 7:
                        raise
                    time.sleep(0.05 * (attempt + 1))
        except Exception:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
            raise

    def get_status(self, bucket: str, item_id: int | str) -> str | None:
        entry = self.data.get(bucket, {}).get(str(item_id))
        if isinstance(entry, dict):
            return entry.get("status")
        return None

    def is_terminal(self, bucket: str, item_id: int | str) -> bool:
        status = self.get_status(bucket, item_id)
        return status in TERMINAL_STATUSES

    def record_account(self, account: AccountInfo, *, status: str = "PROCESSED", error: str = "") -> None:
        self.data["accounts"][str(account.user_id)] = {
            "user_id": account.user_id,
            "username": account.username,
            "display_name": account.display_name,
            "status": status,
            "error": redact_cookies(error),
        }
        self.save()

    def record_group(
        self,
        group: GroupInfo,
        account: AccountInfo,
        *,
        status: str,
        description_cleared: bool = False,
        shout_cleared: bool = False,
        note: str = "",
    ) -> None:
        self.data["groups"][str(group.group_id)] = {
            "group_id": group.group_id,
            "name": group.name,
            "rank": group.rank,
            "is_owner": group.is_owner,
            "can_manage_assets": group.can_manage_assets,
            "can_manage_games": group.can_manage_games,
            "can_manage_group": group.can_manage_group,
            "account_user_id": account.user_id,
            "account_username": account.username,
            "status": status,
            "description_cleared": description_cleared,
            "shout_cleared": shout_cleared,
            "note": redact_cookies(note),
        }
        self.save()

    def record_asset(
        self,
        asset: AssetRecord,
        account: AccountInfo,
        *,
        status: str,
        reason: str = "",
        error: str = "",
    ) -> None:
        self.data["assets"][str(asset.asset_id)] = {
            "asset_id": asset.asset_id,
            "asset_type_id": asset.asset_type_id,
            "asset_type_name": asset.asset_type_name,
            "category": asset.category,
            "name": asset.name,
            "created": asset.created,
            "is_for_sale": asset.is_for_sale,
            "price": asset.price,
            "is_archived": asset.is_archived,
            "owner_type": asset.owner_type,
            "owner_id": asset.owner_id,
            "owner_name": asset.owner_name,
            "is_group_owned": asset.is_group_owned,
            "age_days": asset.age_days,
            "is_ge_180_days": asset.is_ge_180_days,
            "unlock_date_180d": asset.unlock_date_180d,
            "thumbnail_url": asset.thumbnail_url,
            "account_user_id": account.user_id,
            "account_username": account.username,
            "status": status,
            "reason": redact_cookies(reason),
            "error": redact_cookies(error),
        }
        self.save()

    def record_universe(
        self,
        universe: UniverseRecord,
        account: AccountInfo,
        *,
        status: str,
        reason: str = "",
        error: str = "",
    ) -> None:
        self.data["universes"][str(universe.universe_id)] = {
            "universe_id": universe.universe_id,
            "root_place_id": universe.root_place_id,
            "name": universe.name,
            "created": universe.created,
            "is_active": universe.is_active,
            "owner_type": universe.owner_type,
            "owner_id": universe.owner_id,
            "owner_name": universe.owner_name,
            "is_group_owned": universe.is_group_owned,
            "account_user_id": account.user_id,
            "account_username": account.username,
            "status": status,
            "reason": redact_cookies(reason),
            "error": redact_cookies(error),
        }
        self.save()

    def record_badge(
        self,
        badge: dict[str, Any],
        universe: UniverseRecord,
        account: AccountInfo,
        *,
        status: str,
        reason: str = "",
        error: str = "",
    ) -> None:
        badge_id = badge.get("id") or badge.get("badgeId")
        if badge_id is None:
            return
        self.data["badges"][str(badge_id)] = {
            "badge_id": int(badge_id),
            "universe_id": universe.universe_id,
            "name": str(badge.get("name") or ""),
            "owner_type": universe.owner_type,
            "owner_id": universe.owner_id,
            "owner_name": universe.owner_name,
            "is_group_owned": universe.is_group_owned,
            "account_user_id": account.user_id,
            "account_username": account.username,
            "status": status,
            "reason": redact_cookies(reason),
            "error": redact_cookies(error),
        }
        self.save()

    def record_gamepass(
        self,
        gamepass: dict[str, Any],
        universe: UniverseRecord,
        account: AccountInfo,
        *,
        status: str,
        reason: str = "",
        error: str = "",
    ) -> None:
        gp_id = gamepass.get("id") or gamepass.get("gamePassId")
        if gp_id is None:
            return
        self.data["gamepasses"][str(gp_id)] = {
            "gamepass_id": int(gp_id),
            "universe_id": universe.universe_id,
            "name": str(gamepass.get("name") or ""),
            "owner_type": universe.owner_type,
            "owner_id": universe.owner_id,
            "owner_name": universe.owner_name,
            "is_group_owned": universe.is_group_owned,
            "account_user_id": account.user_id,
            "account_username": account.username,
            "status": status,
            "reason": redact_cookies(reason),
            "error": redact_cookies(error),
        }
        self.save()

    def add_visual_review_item(self, asset: AssetRecord, account: AccountInfo) -> None:
        self.data["visual_review_items"][str(asset.asset_id)] = {
            "asset_id": asset.asset_id,
            "asset_type_id": asset.asset_type_id,
            "asset_type_name": asset.asset_type_name,
            "category": asset.category,
            "name": asset.name,
            "created": asset.created,
            "thumbnail_url": asset.thumbnail_url,
            "owner_type": asset.owner_type,
            "owner_id": asset.owner_id,
            "owner_name": asset.owner_name,
            "account_user_id": account.user_id,
            "account_username": account.username,
        }
        self.save()

    def add_support_removal_item(
        self,
        asset: AssetRecord,
        account: AccountInfo,
        *,
        status: str,
        reason: str,
    ) -> None:
        self.data["support_removal_items"][str(asset.asset_id)] = {
            "asset_id": asset.asset_id,
            "asset_type_id": asset.asset_type_id,
            "asset_type_name": asset.asset_type_name,
            "category": asset.category,
            "name": asset.name,
            "owner_type": asset.owner_type,
            "owner_id": asset.owner_id,
            "owner_name": asset.owner_name,
            "is_group_owned": asset.is_group_owned,
            "account_user_id": account.user_id,
            "account_username": account.username,
            "status": status,
            "reason": redact_cookies(reason),
            "unlock_date_180d": asset.unlock_date_180d,
            "url": _asset_support_url(asset),
        }
        self.save()


class ExecutionEngine:
    """Executes strict ordered cleanup across assets, experiences, and groups."""

    def __init__(
        self,
        client: RobloxClient,
        state: StateStore,
        account: AccountInfo,
        *,
        dry_run: bool = False,
    ) -> None:
        self.client = client
        self.state = state
        self.account = account
        self.dry_run = dry_run

    def _call_fallback_chain(
        self,
        attempts: list[tuple[str, str, dict[str, Any] | None]],
        *,
        fallback_statuses: frozenset[int] = _FALLBACK_HTTP_STATUSES,
        stop_if: Any = None,
    ) -> ApiResponse:
        """Execute ordered endpoint attempts until one succeeds, hits a challenge, or stops."""
        last_resp = ApiResponse(ok=False, status=0, error="No endpoints configured")
        for method, url, payload in attempts:
            kwargs: dict[str, Any] = {}
            if payload is not None:
                kwargs["json"] = payload
            resp = self.client.request(method, url, **kwargs)
            last_resp = resp
            if resp.ok or resp.blocked_challenge:
                return resp
            if stop_if is not None and stop_if(resp):
                return resp
            if resp.status not in fallback_statuses:
                return resp
        return last_resp

    def scrub_asset_metadata(self, asset: AssetRecord) -> ApiResponse:
        """Overwrite name='.', description='', and disable copying/comments/distribution."""
        asset_id = asset.asset_id
        attempts = [
            (
                "PATCH",
                f"https://develop.roblox.com/v1/assets/{asset_id}",
                {
                    "name": ".",
                    "description": "",
                    "enableComments": False,
                    "genres": ["All"],
                    "isCopyingAllowed": False,
                },
            ),
            (
                "PATCH",
                f"https://develop.roblox.com/v1/assets/{asset_id}",
                {
                    "name": ".",
                    "description": "",
                    "enableComments": False,
                    "isCopyingAllowed": False,
                },
            ),
            (
                "PATCH",
                f"https://develop.roblox.com/v1/assets/{asset_id}",
                {
                    "name": ".",
                    "description": "",
                },
            ),
            (
                "PATCH",
                f"https://apis.roblox.com/assets/user-auth/v1/assets/{asset_id}",
                {
                    "displayName": ".",
                    "description": "",
                },
            ),
        ]
        resp = self._call_fallback_chain(
            attempts,
            fallback_statuses=frozenset({400, 404, 405, 501}),
        )
        if resp.ok or resp.blocked_challenge:
            return resp
        if resp.status in (400, 415):
            # Open Cloud user-auth multipart fallback with 'request' JSON field
            multipart_resp = self.client.patch(
                f"https://apis.roblox.com/assets/user-auth/v1/assets/{asset_id}",
                files={"request": (None, json.dumps({"displayName": ".", "description": ""}), "application/json")},
            )
            if multipart_resp.ok or multipart_resp.blocked_challenge:
                return multipart_resp
            return multipart_resp
        return resp

    def take_item_offsale(self, asset: AssetRecord) -> ApiResponse:
        """Take a classic clothing or avatar item off-sale immediately."""
        asset_id = asset.asset_id
        attempts = [
            (
                "PATCH",
                f"https://develop.roblox.com/v1/assets/{asset_id}",
                {"isForSale": False},
            ),
            (
                "PATCH",
                f"https://develop.roblox.com/v1/assets/{asset_id}",
                {"name": ".", "description": "", "isForSale": False},
            ),
            (
                "POST",
                f"https://itemconfiguration.roblox.com/v1/assets/{asset_id}/release",
                {
                    "saleStatus": "OffSale",
                    "priceConfiguration": {"priceInRobux": 0},
                    "releaseConfiguration": {"saleAvailabilityLocations": [0, 1]},
                },
            ),
            (
                "POST",
                f"https://itemconfiguration.roblox.com/v1/assets/{asset_id}/release",
                {"saleStatus": "OffSale"},
            ),
            (
                "POST",
                f"https://itemconfiguration.roblox.com/v1/assets/{asset_id}/update-price",
                {"priceConfiguration": {"priceInRobux": 0}, "saleStatus": "OffSale"},
            ),
        ]
        return self._call_fallback_chain(
            attempts,
            fallback_statuses=frozenset({400, 404, 405, 501}),
        )

    def delist_marketplace_item(self, asset: AssetRecord) -> ApiResponse:
        """Delist/archive a classic clothing or avatar item (>= 180 days old)."""
        url = "https://itemconfiguration.roblox.com/v1/delist-item"
        delist_attempts = [
            ("POST", url, {"itemTargetId": asset.asset_id, "itemType": "Asset"}),
            ("POST", url, {"itemTargetId": asset.asset_id, "itemType": 1}),
            ("POST", url, {"assetId": asset.asset_id}),
        ]

        is_classic_2d = asset.category == "classic_clothing" or asset.asset_type_id in {2, 11, 12}
        if is_classic_2d:
            arch_resp = self.archive_dev_asset(asset)
            if (
                arch_resp.ok
                or arch_resp.blocked_challenge
                or _looks_like_age_lock(arch_resp)
                or arch_resp.status not in (404, 405, 501)
            ):
                return arch_resp
            return self._call_fallback_chain(
                delist_attempts,
                fallback_statuses=frozenset({400, 404, 405, 500, 501}),
                stop_if=_looks_like_age_lock,
            )

        resp = self._call_fallback_chain(
            delist_attempts,
            fallback_statuses=frozenset({400, 404, 405, 500, 501}),
            stop_if=_looks_like_age_lock,
        )
        if resp.ok or resp.blocked_challenge or _looks_like_age_lock(resp):
            return resp
        if resp.status in (400, 403, 404, 405, 500, 501):
            return self.archive_dev_asset(asset)
        return resp

    def archive_dev_asset(self, asset: AssetRecord) -> ApiResponse:
        """Archive a developer asset (decal, image, audio, model, mesh, video, animation)."""
        asset_id = asset.asset_id
        attempts = [
            ("POST", f"https://apis.roblox.com/assets/user-auth/v1/assets/{asset_id}:archive", {}),
            ("POST", f"https://develop.roblox.com/v1/assets/{asset_id}/archive", {}),
        ]
        return self._call_fallback_chain(attempts)

    def _is_classic_or_avatar(self, asset: AssetRecord) -> bool:
        return (
            asset.category in CLASSIC_AND_AVATAR_CATEGORIES
            or asset.asset_type_id in CLASSIC_AND_AVATAR_TYPE_IDS
        )

    def process_asset(self, asset: AssetRecord, classification: ClassificationResult) -> str:
        """Route and execute cleanup for a single classified asset."""
        if self.state.is_terminal("assets", asset.asset_id):
            return self.state.get_status("assets", asset.asset_id) or STATUS_ALREADY_ARCHIVED

        action = classification.action
        if action == ACTION_PROTECTED_SKIP:
            self.state.record_asset(
                asset,
                self.account,
                status=STATUS_PROTECTED_SKIP,
                reason=classification.reason,
            )
            return STATUS_PROTECTED_SKIP

        if action == ACTION_ALREADY_ARCHIVED:
            self.state.record_asset(
                asset,
                self.account,
                status=STATUS_ALREADY_ARCHIVED,
                reason=classification.reason,
            )
            return STATUS_ALREADY_ARCHIVED

        if action == ACTION_KEEP:
            self.state.record_asset(
                asset,
                self.account,
                status=STATUS_KEEP,
                reason=classification.reason,
            )
            return STATUS_KEEP

        if action == ACTION_MANUAL_VISUAL_REVIEW:
            self.state.add_visual_review_item(asset, self.account)
            self.state.record_asset(
                asset,
                self.account,
                status=STATUS_MANUAL_VISUAL_REVIEW,
                reason=classification.reason,
            )
            return STATUS_MANUAL_VISUAL_REVIEW

        if action != ACTION_CLEAN_IMMEDIATELY:
            self.state.record_asset(
                asset,
                self.account,
                status=STATUS_FAILED,
                reason=classification.reason,
                error=f"Unknown classification action: {action}",
            )
            return STATUS_FAILED

        if self.dry_run:
            self.state.record_asset(
                asset,
                self.account,
                status=STATUS_DRY_RUN_PREVIEW,
                reason=f"[DRY RUN] Would clean: {classification.reason}",
            )
            return STATUS_DRY_RUN_PREVIEW

        # Step 1: ALWAYS scrub metadata FIRST before off-sale or archive
        step_errors: list[str] = []
        scrub_resp = self.scrub_asset_metadata(asset)
        if scrub_resp.blocked_challenge:
            self.state.record_asset(
                asset,
                self.account,
                status=STATUS_BLOCKED_CHALLENGE,
                reason=classification.reason,
                error=scrub_resp.error or f"HTTP {scrub_resp.status}",
            )
            return STATUS_BLOCKED_CHALLENGE
        if not scrub_resp.ok:
            self.state.record_asset(
                asset,
                self.account,
                status=STATUS_FAILED,
                reason=classification.reason,
                error=f"metadata scrub failed: {scrub_resp.error or f'HTTP {scrub_resp.status}'}",
            )
            return STATUS_FAILED

        # Step 2: Classic 2D Clothing & Avatar Items
        if self._is_classic_or_avatar(asset):
            offsale_resp = self.take_item_offsale(asset)
            if offsale_resp.blocked_challenge:
                self.state.record_asset(
                    asset,
                    self.account,
                    status=STATUS_BLOCKED_CHALLENGE,
                    reason=classification.reason,
                    error=offsale_resp.error or f"HTTP {offsale_resp.status}",
                )
                return STATUS_BLOCKED_CHALLENGE
            if not offsale_resp.ok and asset.is_for_sale is not False:
                step_errors.append(f"offsale: {offsale_resp.error or f'HTTP {offsale_resp.status}'}")

            if not asset.is_ge_180_days:
                reason = (
                    f"{classification.reason}; < 180 days old "
                    f"(unlock date: {asset.unlock_date_180d or 'unknown'})"
                )
                self.state.add_support_removal_item(
                    asset,
                    self.account,
                    status=STATUS_OFFSALE_WIPED_PENDING_180D,
                    reason=reason,
                )
                self.state.record_asset(
                    asset,
                    self.account,
                    status=STATUS_OFFSALE_WIPED_PENDING_180D,
                    reason=reason,
                    error="; ".join(step_errors),
                )
                return STATUS_OFFSALE_WIPED_PENDING_180D

            delist_resp = self.delist_marketplace_item(asset)
            if delist_resp.blocked_challenge:
                self.state.record_asset(
                    asset,
                    self.account,
                    status=STATUS_BLOCKED_CHALLENGE,
                    reason=classification.reason,
                    error=delist_resp.error or f"HTTP {delist_resp.status}",
                )
                return STATUS_BLOCKED_CHALLENGE

            if delist_resp.ok:
                self.state.record_asset(
                    asset,
                    self.account,
                    status=STATUS_ARCHIVED_MARKETPLACE,
                    reason=classification.reason,
                    error="; ".join(step_errors),
                )
                return STATUS_ARCHIVED_MARKETPLACE

            if _looks_like_age_lock(delist_resp):
                reason = (
                    f"{classification.reason}; Roblox age-lock prevented delisting "
                    f"(unlock date: {asset.unlock_date_180d or '180 days from creation'})"
                )
                step_errors.append(delist_resp.error or f"HTTP {delist_resp.status}")
                self.state.add_support_removal_item(
                    asset,
                    self.account,
                    status=STATUS_OFFSALE_WIPED_PENDING_180D,
                    reason=reason,
                )
                self.state.record_asset(
                    asset,
                    self.account,
                    status=STATUS_OFFSALE_WIPED_PENDING_180D,
                    reason=reason,
                    error="; ".join(step_errors),
                )
                return STATUS_OFFSALE_WIPED_PENDING_180D

            if _looks_like_archive_blocked(delist_resp):
                reason = f"{classification.reason}; Roblox blocked self-archiving (metadata wiped & off-sale)"
                step_errors.append(delist_resp.error or f"HTTP {delist_resp.status}")
                self.state.add_support_removal_item(
                    asset,
                    self.account,
                    status=STATUS_WIPED_BLOCKED_ARCHIVE,
                    reason=reason,
                )
                self.state.record_asset(
                    asset,
                    self.account,
                    status=STATUS_WIPED_BLOCKED_ARCHIVE,
                    reason=reason,
                    error="; ".join(step_errors),
                )
                return STATUS_WIPED_BLOCKED_ARCHIVE

            step_errors.append(delist_resp.error or f"Delist/archive failed with HTTP {delist_resp.status}")
            self.state.record_asset(
                asset,
                self.account,
                status=STATUS_FAILED,
                reason=classification.reason,
                error="; ".join(step_errors),
            )
            return STATUS_FAILED

        # Step 3: Dev Assets (Decals, Images, Audio, Models, Meshes, Videos, Animations)
        archive_resp = self.archive_dev_asset(asset)
        if archive_resp.blocked_challenge:
            self.state.record_asset(
                asset,
                self.account,
                status=STATUS_BLOCKED_CHALLENGE,
                reason=classification.reason,
                error=archive_resp.error or f"HTTP {archive_resp.status}",
            )
            return STATUS_BLOCKED_CHALLENGE

        if archive_resp.ok:
            self.state.record_asset(
                asset,
                self.account,
                status=STATUS_ARCHIVED_DEV_ASSET,
                reason=classification.reason,
                error="; ".join(step_errors),
            )
            return STATUS_ARCHIVED_DEV_ASSET

        if _looks_like_archive_blocked(archive_resp):
            reason = f"{classification.reason}; Roblox blocked self-archiving (metadata wiped & distribution disabled)"
            step_errors.append(archive_resp.error or f"HTTP {archive_resp.status}")
            self.state.add_support_removal_item(
                asset,
                self.account,
                status=STATUS_WIPED_BLOCKED_ARCHIVE,
                reason=reason,
            )
            self.state.record_asset(
                asset,
                self.account,
                status=STATUS_WIPED_BLOCKED_ARCHIVE,
                reason=reason,
                error="; ".join(step_errors),
            )
            return STATUS_WIPED_BLOCKED_ARCHIVE

        step_errors.append(archive_resp.error or f"Archive failed with HTTP {archive_resp.status}")
        self.state.record_asset(
            asset,
            self.account,
            status=STATUS_FAILED,
            reason=classification.reason,
            error="; ".join(step_errors),
        )
        return STATUS_FAILED

    def _process_place(self, place: dict[str, Any]) -> ApiResponse:
        place_id = place.get("id") or place.get("placeId")
        if place_id is None:
            return ApiResponse(ok=True, status=200)
        attempts = [
            (
                "PATCH",
                f"https://develop.roblox.com/v2/places/{int(place_id)}",
                {"name": ".", "description": "", "allowCopying": False},
            ),
            (
                "PATCH",
                f"https://develop.roblox.com/v1/places/{int(place_id)}",
                {"name": ".", "description": ""},
            ),
        ]
        return self._call_fallback_chain(
            attempts,
            fallback_statuses=frozenset({400, 404, 405, 501}),
        )

    def _process_badge(
        self,
        badge: dict[str, Any],
        universe: UniverseRecord,
        classification: ClassificationResult,
    ) -> str:
        badge_id = badge.get("id") or badge.get("badgeId")
        if badge_id is None:
            return STATUS_KEEP
        if self.state.is_terminal("badges", badge_id):
            return self.state.get_status("badges", badge_id) or STATUS_PRIVATED_WIPED

        if classification.action == ACTION_PROTECTED_SKIP:
            self.state.record_badge(
                badge, universe, self.account, status=STATUS_PROTECTED_SKIP, reason=classification.reason
            )
            return STATUS_PROTECTED_SKIP

        if classification.action == ACTION_KEEP:
            self.state.record_badge(
                badge, universe, self.account, status=STATUS_KEEP, reason=classification.reason
            )
            return STATUS_KEEP

        if self.dry_run:
            self.state.record_badge(
                badge,
                universe,
                self.account,
                status=STATUS_DRY_RUN_PREVIEW,
                reason=f"[DRY RUN] Would disable & wipe: {classification.reason}",
            )
            return STATUS_DRY_RUN_PREVIEW

        resp = self.client.patch(
            f"https://badges.roblox.com/v1/badges/{int(badge_id)}",
            json={"name": ".", "description": "", "enabled": False},
        )
        if resp.blocked_challenge:
            self.state.record_badge(
                badge,
                universe,
                self.account,
                status=STATUS_BLOCKED_CHALLENGE,
                reason=classification.reason,
                error=resp.error or f"HTTP {resp.status}",
            )
            return STATUS_BLOCKED_CHALLENGE
        if resp.ok:
            self.state.record_badge(
                badge, universe, self.account, status=STATUS_PRIVATED_WIPED, reason=classification.reason
            )
            return STATUS_PRIVATED_WIPED
        self.state.record_badge(
            badge,
            universe,
            self.account,
            status=STATUS_FAILED,
            reason=classification.reason,
            error=resp.error or f"HTTP {resp.status}",
        )
        return STATUS_FAILED

    def _process_gamepass(
        self,
        gamepass: dict[str, Any],
        universe: UniverseRecord,
        classification: ClassificationResult,
    ) -> str:
        gp_id = gamepass.get("id") or gamepass.get("gamePassId")
        if gp_id is None:
            return STATUS_KEEP
        if self.state.is_terminal("gamepasses", gp_id):
            return self.state.get_status("gamepasses", gp_id) or STATUS_PRIVATED_WIPED

        if classification.action == ACTION_PROTECTED_SKIP:
            self.state.record_gamepass(
                gamepass, universe, self.account, status=STATUS_PROTECTED_SKIP, reason=classification.reason
            )
            return STATUS_PROTECTED_SKIP

        if classification.action == ACTION_KEEP:
            self.state.record_gamepass(
                gamepass, universe, self.account, status=STATUS_KEEP, reason=classification.reason
            )
            return STATUS_KEEP

        if self.dry_run:
            self.state.record_gamepass(
                gamepass,
                universe,
                self.account,
                status=STATUS_DRY_RUN_PREVIEW,
                reason=f"[DRY RUN] Would take off-sale & wipe: {classification.reason}",
            )
            return STATUS_DRY_RUN_PREVIEW

        uid = universe.universe_id
        url = f"https://apis.roblox.com/game-passes/v1/universes/{uid}/game-passes/{int(gp_id)}"
        resp = self.client.patch(
            url,
            files={
                "name": (None, "."),
                "description": (None, ""),
                "isForSale": (None, "false"),
            },
        )
        if not resp.ok and not resp.blocked_challenge and resp.status == 400:
            raw_price = gamepass.get("price")
            price_val = str(int(raw_price)) if isinstance(raw_price, (int, float)) and raw_price >= 1 else "1"
            resp = self.client.patch(
                url,
                files={
                    "name": (None, "."),
                    "description": (None, ""),
                    "isForSale": (None, "false"),
                    "price": (None, price_val),
                },
            )

        if resp.blocked_challenge:
            self.state.record_gamepass(
                gamepass,
                universe,
                self.account,
                status=STATUS_BLOCKED_CHALLENGE,
                reason=classification.reason,
                error=resp.error or f"HTTP {resp.status}",
            )
            return STATUS_BLOCKED_CHALLENGE
        if resp.ok:
            self.state.record_gamepass(
                gamepass, universe, self.account, status=STATUS_PRIVATED_WIPED, reason=classification.reason
            )
            return STATUS_PRIVATED_WIPED
        self.state.record_gamepass(
            gamepass,
            universe,
            self.account,
            status=STATUS_FAILED,
            reason=classification.reason,
            error=resp.error or f"HTTP {resp.status}",
        )
        return STATUS_FAILED

    def process_universe(
        self,
        universe: UniverseRecord,
        classification: ClassificationResult,
        badge_classifications: dict[int, ClassificationResult] | None = None,
        gamepass_classifications: dict[int, ClassificationResult] | None = None,
    ) -> str:
        """Deactivate, private, and scrub an un-protected experience plus its places/badges/gamepasses."""
        badge_map = badge_classifications or {}
        gp_map = gamepass_classifications or {}

        if not self.state.is_terminal("universes", universe.universe_id):
            if classification.action == ACTION_PROTECTED_SKIP:
                self.state.record_universe(
                    universe,
                    self.account,
                    status=STATUS_PROTECTED_SKIP,
                    reason=classification.reason,
                )
            elif classification.action == ACTION_CLEAN_IMMEDIATELY and self.dry_run:
                self.state.record_universe(
                    universe,
                    self.account,
                    status=STATUS_DRY_RUN_PREVIEW,
                    reason=f"[DRY RUN] Would private & wipe: {classification.reason}",
                )
            elif classification.action == ACTION_CLEAN_IMMEDIATELY:
                errors: list[str] = []
                # 1. Scrub universe metadata first
                cfg_resp = self._call_fallback_chain(
                    [
                        (
                            "PATCH",
                            f"https://develop.roblox.com/v2/universes/{universe.universe_id}/configuration",
                            {
                                "name": ".",
                                "description": "",
                                "promotionalText": "",
                                "isFriendsOnly": True,
                                "isForSale": False,
                                "allowPrivateServers": False,
                            },
                        ),
                        (
                            "PATCH",
                            f"https://develop.roblox.com/v2/universes/{universe.universe_id}/configuration",
                            {"name": ".", "description": "", "isFriendsOnly": True},
                        ),
                        (
                            "PATCH",
                            f"https://develop.roblox.com/v2/universes/{universe.universe_id}/configuration",
                            {"name": ".", "description": ""},
                        ),
                        (
                            "PATCH",
                            f"https://develop.roblox.com/v1/universes/{universe.universe_id}/configuration",
                            {"name": ".", "description": ""},
                        ),
                    ],
                    fallback_statuses=frozenset({400, 403, 404, 405, 501}),
                )
                if cfg_resp.blocked_challenge:
                    self.state.record_universe(
                        universe,
                        self.account,
                        status=STATUS_BLOCKED_CHALLENGE,
                        reason=classification.reason,
                        error=cfg_resp.error,
                    )
                    return STATUS_BLOCKED_CHALLENGE
                if not cfg_resp.ok:
                    errors.append(f"universe config: {cfg_resp.error}")

                # 2. Deactivate / set private
                deact_resp = self.client.post(
                    f"https://develop.roblox.com/v1/universes/{universe.universe_id}/deactivate",
                    json={},
                )
                if deact_resp.blocked_challenge:
                    self.state.record_universe(
                        universe,
                        self.account,
                        status=STATUS_BLOCKED_CHALLENGE,
                        reason=classification.reason,
                        error=deact_resp.error,
                    )
                    return STATUS_BLOCKED_CHALLENGE
                if not deact_resp.ok:
                    errors.append(f"deactivate: {deact_resp.error}")

                # 3. Scrub root and sub places
                seen_places: set[int] = set()
                places_to_scrub = list(universe.places)
                if universe.root_place_id is not None:
                    places_to_scrub.insert(0, {"id": universe.root_place_id})
                for place in places_to_scrub:
                    pid = place.get("id") or place.get("placeId")
                    if pid is None or int(pid) in seen_places:
                        continue
                    seen_places.add(int(pid))
                    p_resp = self._process_place(place)
                    if p_resp.blocked_challenge:
                        self.state.record_universe(
                            universe,
                            self.account,
                            status=STATUS_BLOCKED_CHALLENGE,
                            reason=classification.reason,
                            error=p_resp.error,
                        )
                        return STATUS_BLOCKED_CHALLENGE
                    if not p_resp.ok:
                        errors.append(f"place {pid}: {p_resp.error}")

                final_status = STATUS_PRIVATED_WIPED if deact_resp.ok else STATUS_FAILED
                self.state.record_universe(
                    universe,
                    self.account,
                    status=final_status,
                    reason=classification.reason,
                    error="; ".join(errors),
                )
            else:
                self.state.record_universe(
                    universe,
                    self.account,
                    status=STATUS_KEEP,
                    reason=classification.reason,
                )

        # Process badges and gamepasses
        default_cls = classification
        for badge in universe.badges:
            bid = badge.get("id") or badge.get("badgeId")
            b_cls = badge_map.get(int(bid), default_cls) if bid is not None else default_cls
            self._process_badge(badge, universe, b_cls)

        for gp in universe.gamepasses:
            gid = gp.get("id") or gp.get("gamePassId")
            g_cls = gp_map.get(int(gid), default_cls) if gid is not None else default_cls
            self._process_gamepass(gp, universe, g_cls)

        return self.state.get_status("universes", universe.universe_id) or STATUS_PRIVATED_WIPED

    def process_group_cleanup(self, group: GroupInfo) -> str:
        """Clear group description and shout after all group items are processed."""
        if self.state.is_terminal("groups", group.group_id):
            return self.state.get_status("groups", group.group_id) or STATUS_GROUP_CLEANED

        if self.dry_run:
            self.state.record_group(
                group,
                self.account,
                status=STATUS_DRY_RUN_PREVIEW,
                note="[DRY RUN] Would clear group description and shout",
            )
            return STATUS_DRY_RUN_PREVIEW

        desc_resp = self.client.patch(
            f"https://groups.roblox.com/v1/groups/{group.group_id}/description",
            json={"description": ""},
        )
        if desc_resp.blocked_challenge:
            self.state.record_group(
                group,
                self.account,
                status=STATUS_BLOCKED_CHALLENGE,
                note=f"Blocked by challenge clearing description: {desc_resp.error}",
            )
            return STATUS_BLOCKED_CHALLENGE

        shout_resp = self.client.patch(
            f"https://groups.roblox.com/v1/groups/{group.group_id}/status",
            json={"message": ""},
        )
        if shout_resp.blocked_challenge:
            self.state.record_group(
                group,
                self.account,
                status=STATUS_BLOCKED_CHALLENGE,
                description_cleared=desc_resp.ok,
                note=f"Blocked by challenge clearing shout: {shout_resp.error}",
            )
            return STATUS_BLOCKED_CHALLENGE

        notes: list[str] = []
        if not desc_resp.ok:
            notes.append(f"description HTTP {desc_resp.status}: {desc_resp.error}")
        if not shout_resp.ok:
            notes.append(f"shout HTTP {shout_resp.status}: {shout_resp.error}")

        status = STATUS_GROUP_CLEANED if (desc_resp.ok or shout_resp.ok or not group.can_manage_group) else STATUS_FAILED
        if not desc_resp.ok and not shout_resp.ok and (desc_resp.status == 403 or shout_resp.status == 403):
            status = STATUS_GROUP_CLEANED
            notes.append("alt lacks group description/shout edit permission")

        self.state.record_group(
            group,
            self.account,
            status=status,
            description_cleared=desc_resp.ok,
            shout_cleared=shout_resp.ok,
            note="; ".join(notes),
        )
        return status
