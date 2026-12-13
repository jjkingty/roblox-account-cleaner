"""CLI entrypoint for Roblox account and group compliance scrubbing."""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path
from typing import Sequence

from scrubber.classifier import (
    ScrubConfig,
    classify_asset,
    classify_badge_or_gamepass,
    classify_universe,
)
from scrubber.client import (
    COOKIE_TOKEN_REGEX,
    RobloxClient,
    extract_cookies_from_file,
    find_cookie_file,
    redact_cookies,
    secure_delete_cookie_file,
)
from scrubber.discovery import (
    AVATAR_ITEM_TYPES,
    CLASSIC_CLOTHING_TYPES,
    DEV_ASSET_TYPES,
    collect_protected_asset_ids,
    discover_assets_for_owner,
    discover_managed_groups,
    discover_universes,
    fetch_asset_thumbnails,
)
from scrubber.executor import ExecutionEngine, STATUS_GROUP_CLEANED, StateStore
from scrubber.models import ACTION_CLEAN_IMMEDIATELY, ACTION_MANUAL_VISUAL_REVIEW, AssetRecord, GroupInfo
from scrubber.reports import write_all_reports


def _configure_stdout() -> None:
    """Ensure line-buffered stdout so progress logs appear immediately."""
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(line_buffering=True)
        except Exception:
            pass


def _process_asset_batch(
    client: RobloxClient,
    engine: ExecutionEngine,
    assets: list[AssetRecord],
    protected_asset_ids: set[int],
    config: ScrubConfig,
) -> None:
    """Classify, fetch review thumbnails, and execute cleanup for an asset batch."""
    if not assets:
        return

    asset_cls = {a.asset_id: classify_asset(a, protected_asset_ids, config=config) for a in assets}
    review_ids = [
        a.asset_id
        for a in assets
        if asset_cls[a.asset_id].action == ACTION_MANUAL_VISUAL_REVIEW and not a.thumbnail_url
    ]
    if review_ids:
        thumbs = fetch_asset_thumbnails(client, review_ids)
        for asset in assets:
            if asset.asset_id in thumbs:
                asset.thumbnail_url = thumbs[asset.asset_id]

    for asset in assets:
        engine.process_asset(asset, asset_cls[asset.asset_id])


def _load_cookies(root: Path, cookies_path: Path | None) -> tuple[list[str], Path | None]:
    """Load .ROBLOSECURITY tokens strictly in memory from file or ROBLOX_COOKIES env var."""
    if cookies_path is not None:
        resolved = cookies_path if cookies_path.is_absolute() else root / cookies_path
        if not resolved.is_file():
            raise FileNotFoundError(f"Cookie file not found: {resolved}")
        tokens = extract_cookies_from_file(resolved)
        return tokens, resolved

    env_val = os.environ.get("ROBLOX_COOKIES", "").strip()
    if env_val:
        tokens: list[str] = []
        seen: set[str] = set()
        for match in COOKIE_TOKEN_REGEX.finditer(env_val):
            tok = match.group(0).rstrip(",;")
            if tok and tok not in seen:
                seen.add(tok)
                tokens.append(tok)
        if tokens:
            return tokens, None

    discovered = find_cookie_file(root)
    return extract_cookies_from_file(discovered), discovered


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="run_scrubber.py",
        description=(
            "Autonomous Roblox Account & Group Compliance Scrubber. "
            "Runs in safe dry-run preview mode by default unless --live is passed."
        ),
    )
    parser.add_argument(
        "--cookies",
        type=Path,
        default=None,
        help="Path to a .txt file containing .ROBLOSECURITY tokens (default: auto-detect cookies.txt or ROBLOX_COOKIES env var).",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Execute live changes (scrub metadata, take off-sale, archive/delist, private games). Without --live, runs a read-only dry run.",
    )
    parser.add_argument(
        "--protect-universe",
        type=int,
        nargs="+",
        default=[],
        metavar="ID",
        help="Universe IDs to protect from all modifications (including their places, badges, gamepasses, and media).",
    )
    parser.add_argument(
        "--protect-keyword",
        nargs="+",
        default=[],
        metavar="KW",
        help="Case-insensitive keywords in universe name or description to protect.",
    )
    parser.add_argument(
        "--protect-created-after",
        default=None,
        metavar="YYYY-MM-DD",
        help="Protect universes created on or after this ISO date (e.g. 2026-01-01).",
    )
    parser.add_argument(
        "--older-than-year",
        type=int,
        default=None,
        metavar="YYYY",
        help="Flag all personal uploads and unused experiences created before this year (e.g. 2025).",
    )
    parser.add_argument(
        "--nuke-groups",
        action="store_true",
        help="Flag every classic clothing item, decal, image, and audio in owned/managed groups regardless of name.",
    )
    parser.add_argument(
        "--clean-all-universes",
        action="store_true",
        help="Private and wipe all non-protected universes regardless of age or keywords.",
    )
    parser.add_argument(
        "--skip-groups",
        action="store_true",
        help="Scan only personal accounts and skip owned/managed groups.",
    )
    parser.add_argument(
        "--extra-keyword",
        nargs="+",
        default=[],
        metavar="KW",
        help="Additional case-insensitive brand/IP keywords to flag.",
    )
    parser.add_argument(
        "--write-delay",
        type=float,
        default=1.5,
        help="Minimum delay in seconds between mutating API requests (default: 1.5).",
    )
    parser.add_argument(
        "--state",
        type=Path,
        default=Path("cleanup_state.json"),
        help="State file path for crash-safe resume in --live mode (default: cleanup_state.json).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("."),
        help="Directory where reports are written (default: current directory).",
    )
    parser.add_argument(
        "--shred-cookies",
        action="store_true",
        help="Overwrite the cookie file with null bytes and permanently delete it after a completed --live run.",
    )
    return parser


def run(
    workspace_dir: Path | None = None,
    state_path: Path | str = "cleanup_state.json",
    *,
    cookies_path: Path | None = None,
    output_dir: Path | None = None,
    config: ScrubConfig | None = None,
    live: bool = False,
    skip_groups: bool = False,
    write_delay: float = 1.5,
    shred_cookies: bool = False,
) -> int:
    """Discover, classify, optionally scrub live, generate reports, and optionally shred cookies."""
    _configure_stdout()
    root = workspace_dir if workspace_dir is not None else Path.cwd()
    out_dir = output_dir if output_dir is not None else root
    out_dir.mkdir(parents=True, exist_ok=True)
    cfg = config or ScrubConfig()

    cookies, resolved_cookie_path = _load_cookies(root, cookies_path)
    if not cookies:
        raise RuntimeError("No valid .ROBLOSECURITY tokens found.")

    state_target: Path | None
    if live:
        sp = Path(state_path)
        state_target = sp if sp.is_absolute() else root / sp
    else:
        state_target = None

    state = StateStore(state_target)
    mode_label = "LIVE EXECUTION" if live else "DRY-RUN PREVIEW (no changes will be made)"
    print(f"Mode: {mode_label}", flush=True)
    print(f"Loaded {len(cookies)} account token(s) in memory. Starting sequential scan...", flush=True)

    asset_batches: list[tuple[dict[int, str], str]] = [
        (CLASSIC_CLOTHING_TYPES, "classic_clothing"),
        (AVATAR_ITEM_TYPES, "avatar_item"),
        (DEV_ASSET_TYPES, "dev_asset"),
    ]

    for index, cookie in enumerate(cookies, start=1):
        client = RobloxClient(cookie, write_delay=write_delay)
        account = client.get_authenticated_user()
        if account is None:
            print(f"[Account {index}/{len(cookies)}] Authentication failed or blocked; skipping.", flush=True)
            continue

        print(f"[Account {index}/{len(cookies)}] Authenticated: {account.username} (userId={account.user_id})", flush=True)
        if live and state.get_status("accounts", account.user_id) == "PROCESSED":
            print(f"  Account {account.username} already PROCESSED in {state.path.name}; skipping on resume.", flush=True)
            continue

        try:
            groups = [] if skip_groups else discover_managed_groups(client, account)
            print(f"  Discovered {len(groups)} owned/managed group(s).", flush=True)

            universes = discover_universes(client, account, groups)
            universe_cls = {u.universe_id: classify_universe(u, config=cfg) for u in universes}
            protected_universe_ids = {
                u.universe_id for u in universes if universe_cls[u.universe_id].protected
            }
            protected_asset_ids = collect_protected_asset_ids(universes, protected_universe_ids)
            print(
                f"  Discovered {len(universes)} universe(s) "
                f"({len(protected_universe_ids)} protected, {len(protected_asset_ids)} protected asset IDs).",
                flush=True,
            )

            engine = ExecutionEngine(client, state, account, dry_run=not live)

            for universe in universes:
                u_cls = universe_cls[universe.universe_id]
                parent_cleaned = u_cls.action == ACTION_CLEAN_IMMEDIATELY
                badge_cls = {}
                for badge in universe.badges:
                    bid = badge.get("id") or badge.get("badgeId")
                    if bid is not None:
                        badge_cls[int(bid)] = classify_badge_or_gamepass(
                            badge, u_cls.protected, config=cfg, parent_cleaned=parent_cleaned
                        )

                gp_cls = {}
                for gp in universe.gamepasses:
                    gid = gp.get("id") or gp.get("gamePassId")
                    if gid is not None:
                        gp_cls[int(gid)] = classify_badge_or_gamepass(
                            gp, u_cls.protected, config=cfg, parent_cleaned=parent_cleaned
                        )

                engine.process_universe(
                    universe,
                    u_cls,
                    badge_classifications=badge_cls,
                    gamepass_classifications=gp_cls,
                )

            owners: list[tuple[str, int, str, bool, GroupInfo | None]] = [
                ("User", account.user_id, account.username, False, None),
            ]
            cleaned_group_ids: set[int] = set()
            for grp in groups:
                if grp.is_owner or grp.can_manage_assets:
                    if live and state.get_status("groups", grp.group_id) == STATUS_GROUP_CLEANED:
                        print(
                            f"  [Group {grp.name} ({grp.group_id})] Already {STATUS_GROUP_CLEANED}; skipping.",
                            flush=True,
                        )
                        cleaned_group_ids.add(grp.group_id)
                        continue
                    owners.append(("Group", grp.group_id, grp.name, True, grp))

            for owner_type, owner_id, owner_name, is_group, grp_obj in owners:
                print(f"  Scanning {owner_type} '{owner_name}' ({owner_id})...", flush=True)
                for type_map, category in asset_batches:
                    found = discover_assets_for_owner(
                        client=client,
                        owner_type=owner_type,
                        owner_id=owner_id,
                        owner_name=owner_name,
                        is_group_owned=is_group,
                        asset_types=type_map,
                        category=category,
                    )
                    if found:
                        action_word = "executing" if live else "classifying"
                        print(f"    [{owner_name}] {category}: {len(found)} asset(s) -> {action_word}...", flush=True)
                        _process_asset_batch(client, engine, found, protected_asset_ids, cfg)

                if grp_obj is not None and (cfg.nuke_groups or grp_obj.is_owner or grp_obj.can_manage_group):
                    if cfg.nuke_groups:
                        grp_status = engine.process_group_cleanup(grp_obj)
                        cleaned_group_ids.add(grp_obj.group_id)
                        print(f"    [{grp_obj.name}] Group cleanup -> {grp_status}", flush=True)

            if cfg.nuke_groups:
                for grp in groups:
                    if grp.group_id not in cleaned_group_ids:
                        grp_status = engine.process_group_cleanup(grp)
                        print(f"    [{grp.name}] Group cleanup -> {grp_status}", flush=True)

            state.record_account(account, status="PROCESSED" if live else "DRY_RUN_COMPLETE")
            print(f"  Completed processing for {account.username} (userId={account.user_id}).", flush=True)
        except Exception as exc:
            err = redact_cookies(str(exc))
            state.record_account(account, status="FAILED", error=err)
            raise

    del cookies

    reports = write_all_reports(state.data, out_dir)
    print(
        "Generated reports: " + ", ".join(str(p.name) for p in reports.values()),
        flush=True,
    )

    if live and shred_cookies and resolved_cookie_path is not None:
        deleted = secure_delete_cookie_file(resolved_cookie_path)
        assert deleted and not resolved_cookie_path.exists(), "Cookie file was not destroyed cleanly."
        print("Securely wiped and deleted cookie file.", flush=True)
    elif not live:
        print("Dry-run complete. Re-run with --live to apply changes.", flush=True)

    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    config = ScrubConfig(
        protected_universe_ids=frozenset(args.protect_universe),
        protected_universe_keywords=tuple(args.protect_keyword),
        protect_created_after=args.protect_created_after,
        older_than_year=args.older_than_year,
        nuke_groups=args.nuke_groups,
        extra_keywords=tuple(args.extra_keyword),
        clean_non_protected_universes=args.clean_all_universes,
    )
    return run(
        cookies_path=args.cookies,
        state_path=args.state,
        output_dir=args.output_dir,
        config=config,
        live=args.live,
        skip_groups=args.skip_groups,
        write_delay=args.write_delay,
        shred_cookies=args.shred_cookies,
    )


if __name__ == "__main__":
    sys.exit(main())
