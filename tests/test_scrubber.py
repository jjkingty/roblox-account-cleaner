"""Comprehensive unit tests for the Roblox account compliance scrubber.

All tests use isolated temporary directories and mocked HTTP sessions;
no real cookie files or live network endpoints are touched.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from scrubber.classifier import (
    ScrubConfig,
    classify_asset,
    classify_badge_or_gamepass,
    classify_universe,
    is_protected_universe,
    match_risky_keywords,
)
from scrubber.client import (
    RobloxClient,
    extract_cookies_from_file,
    find_cookie_file,
    redact_cookies,
    secure_delete_cookie_file,
)
from scrubber.discovery import collect_protected_asset_ids, compute_age_fields
from scrubber.executor import (
    STATUS_ALREADY_ARCHIVED,
    STATUS_ARCHIVED_DEV_ASSET,
    STATUS_ARCHIVED_MARKETPLACE,
    STATUS_BLOCKED_CHALLENGE,
    STATUS_DRY_RUN_PREVIEW,
    STATUS_GROUP_CLEANED,
    STATUS_KEEP,
    STATUS_MANUAL_VISUAL_REVIEW,
    STATUS_OFFSALE_WIPED_PENDING_180D,
    STATUS_PRIVATED_WIPED,
    STATUS_PROTECTED_SKIP,
    STATUS_WIPED_BLOCKED_ARCHIVE,
    ExecutionEngine,
    StateStore,
)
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
from scrubber.reports import write_all_reports

FAKE_COOKIE = "_|WARNING:-DO-NOT-SHARE-THIS.--Sharing-this-will-allow-someone-to-log-in-as-you_SYNTHETIC_TEST_TOKEN_12345"
FAKE_COOKIE_2 = "_|WARNING:-DO-NOT-SHARE-THIS.--Sharing-this-will-allow-someone-to-log-in-as-you_SYNTHETIC_TEST_TOKEN_67890"


def _make_asset(
    *,
    asset_id: int = 1001,
    asset_type_id: int = 11,
    asset_type_name: str = "Shirt",
    name: str = "Benign Shirt",
    description: str = "",
    created: str | None = "2024-05-01T00:00:00Z",
    is_for_sale: bool | None = True,
    price: int | None = 5,
    is_archived: bool = False,
    owner_type: str = "User",
    owner_id: int = 42,
    owner_name: str = "TestUser",
    is_group_owned: bool = False,
    age_days: int | None = 400,
    is_ge_180_days: bool = True,
    unlock_date_180d: str | None = "2024-10-28",
    thumbnail_url: str | None = None,
    category: str = "classic_clothing",
) -> AssetRecord:
    return AssetRecord(
        asset_id=asset_id,
        asset_type_id=asset_type_id,
        asset_type_name=asset_type_name,
        name=name,
        description=description,
        created=created,
        is_for_sale=is_for_sale,
        price=price,
        is_archived=is_archived,
        owner_type=owner_type,
        owner_id=owner_id,
        owner_name=owner_name,
        is_group_owned=is_group_owned,
        age_days=age_days,
        is_ge_180_days=is_ge_180_days,
        unlock_date_180d=unlock_date_180d,
        thumbnail_url=thumbnail_url,
        category=category,
    )


def _make_universe(
    *,
    universe_id: int = 9001,
    root_place_id: int | None = 90001,
    name: str = "Old Obby",
    description: str = "Just an old game",
    created: str | None = "2023-03-15T12:00:00Z",
    is_active: bool = True,
    owner_type: str = "User",
    owner_id: int = 42,
    owner_name: str = "TestUser",
    is_group_owned: bool = False,
    places: list[dict] | None = None,
    badges: list[dict] | None = None,
    gamepasses: list[dict] | None = None,
    media: list[dict] | None = None,
) -> UniverseRecord:
    return UniverseRecord(
        universe_id=universe_id,
        root_place_id=root_place_id,
        name=name,
        description=description,
        created=created,
        is_active=is_active,
        owner_type=owner_type,
        owner_id=owner_id,
        owner_name=owner_name,
        is_group_owned=is_group_owned,
        places=places if places is not None else [{"id": root_place_id, "name": name}],
        badges=badges if badges is not None else [],
        gamepasses=gamepasses if gamepasses is not None else [],
        icon_url=None,
        media=media if media is not None else [],
    )


def _mock_http_response(
    status_code: int = 200,
    json_data: object = None,
    text: str | None = None,
    headers: dict[str, str] | None = None,
) -> mock.MagicMock:
    resp = mock.MagicMock()
    resp.status_code = status_code
    resp.headers = headers or {}
    if json_data is not None:
        resp.text = json.dumps(json_data)
        resp.json.return_value = json_data
    elif text is not None:
        resp.text = text
        resp.json.side_effect = ValueError("No JSON")
    else:
        resp.text = ""
        resp.json.side_effect = ValueError("Empty")
    return resp


class TestProtectedUniverseAndAssets(unittest.TestCase):
    """Tests for configurable universe protection rules across universes and nested items."""

    def test_protected_by_id_and_created_after_cutoff(self) -> None:
        cfg = ScrubConfig(
            protected_universe_ids=frozenset({9001}),
            protect_created_after="2026-11-01",
            older_than_year=2026,
        )
        id_uni = _make_universe(universe_id=9001, name="Legacy Protected", description="", created="2021-01-01T00:00:00Z")
        new_uni = _make_universe(universe_id=9002, name="Another Place", description="", created="2026-12-10T18:30:00Z")
        old_uni = _make_universe(universe_id=9003, name="Old Place", description="", created="2025-10-31T23:59:59Z")

        self.assertTrue(is_protected_universe(id_uni, cfg)[0])
        self.assertTrue(is_protected_universe(new_uni, cfg)[0])
        self.assertFalse(is_protected_universe(old_uni, cfg)[0])

        self.assertEqual(classify_universe(id_uni, cfg).action, ACTION_PROTECTED_SKIP)
        self.assertTrue(classify_universe(new_uni, cfg).protected)
        self.assertEqual(classify_universe(old_uni, cfg).action, ACTION_CLEAN_IMMEDIATELY)

    def test_default_config_keeps_clean_universe_and_protects_keywords(self) -> None:
        clean_uni = _make_universe(universe_id=9100, name="Original Obby", description="Fun obstacle course", created="2023-05-01T00:00:00Z")
        self.assertEqual(classify_universe(clean_uni).action, ACTION_KEEP)

        cfg = ScrubConfig(protected_universe_keywords=("Showcase", "MainHub"), clean_non_protected_universes=True)
        for kw in ("Showcase", "MainHub"):
            uni_name = _make_universe(name=f"My {kw} v2", description="Welcome", created="2024-01-01T00:00:00Z")
            uni_desc = _make_universe(name="Vibe Place", description=f"Official {kw.lower()} experience", created="2024-01-01T00:00:00Z")
            self.assertTrue(is_protected_universe(uni_name, cfg)[0])
            self.assertTrue(is_protected_universe(uni_desc, cfg)[0])
            self.assertEqual(classify_universe(uni_name, cfg).action, ACTION_PROTECTED_SKIP)
            self.assertEqual(classify_universe(uni_desc, cfg).action, ACTION_PROTECTED_SKIP)

    def test_protected_universe_protects_places_badges_gamepasses_and_linked_assets(self) -> None:
        cfg = ScrubConfig(protected_universe_keywords=("Hub",), protect_created_after="2026-11-01")
        hub = _make_universe(
            universe_id=777,
            root_place_id=77701,
            name="My Main Hub",
            created="2026-11-20T00:00:00Z",
            places=[{"id": 77701, "name": "Lobby"}, {"id": 77702, "name": "VIP Lounge"}],
            badges=[{"id": 501, "name": "Joined Hub", "iconImageId": 88001}],
            gamepasses=[{"id": 601, "name": "VIP Pass", "displayIconImageAssetId": 88002}],
            media=[{"targetId": 88003}],
        )
        protected_ids = collect_protected_asset_ids([hub], {hub.universe_id})
        self.assertEqual(protected_ids, {77701, 77702, 88001, 88002, 88003})

        linked_decal = _make_asset(
            asset_id=88001,
            asset_type_id=13,
            asset_type_name="Decal",
            name="Nike Swoosh Logo",
            created="2023-01-01T00:00:00Z",
            category="dev_asset",
        )
        self.assertEqual(classify_asset(linked_decal, protected_ids, cfg).action, ACTION_PROTECTED_SKIP)
        self.assertEqual(classify_badge_or_gamepass(hub.badges[0], parent_protected=True, config=cfg).action, ACTION_PROTECTED_SKIP)
        self.assertEqual(classify_badge_or_gamepass(hub.gamepasses[0], parent_protected=True, config=cfg).action, ACTION_PROTECTED_SKIP)

        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(Path(tmp) / "state.json")
            client = RobloxClient(FAKE_COOKIE, read_delay=0, write_delay=0)
            client.request = mock.MagicMock()
            account = AccountInfo(user_id=42, username="Owner", display_name="Owner")
            engine = ExecutionEngine(client, state, account)

            status = engine.process_universe(
                hub,
                classify_universe(hub, cfg),
                badge_classifications={501: classify_badge_or_gamepass(hub.badges[0], True, cfg)},
                gamepass_classifications={601: classify_badge_or_gamepass(hub.gamepasses[0], True, cfg)},
            )
            self.assertEqual(status, STATUS_PROTECTED_SKIP)
            self.assertEqual(state.get_status("universes", 777), STATUS_PROTECTED_SKIP)
            self.assertEqual(state.get_status("badges", 501), STATUS_PROTECTED_SKIP)
            self.assertEqual(state.get_status("gamepasses", 601), STATUS_PROTECTED_SKIP)
            client.request.assert_not_called()


class TestAssetClassificationRouting(unittest.TestCase):
    """Tests for group nuke opt-in, extra keywords, and personal asset classification rules."""

    def test_group_nuke_opt_in_vs_default(self) -> None:
        nuke_types = [
            (11, "Shirt", "classic_clothing"),
            (12, "Pants", "classic_clothing"),
            (2, "T-Shirt", "classic_clothing"),
            (13, "Decal", "dev_asset"),
            (1, "Image", "dev_asset"),
            (3, "Audio", "dev_asset"),
        ]
        nuke_cfg = ScrubConfig(nuke_groups=True)
        for type_id, type_name, category in nuke_types:
            asset = _make_asset(
                asset_id=2000 + type_id,
                asset_type_id=type_id,
                asset_type_name=type_name,
                name="Plain Minimalist Pastel Gradient",
                description="Original art",
                created="2026-12-01T00:00:00Z",
                is_group_owned=True,
                owner_type="Group",
                owner_id=555,
                owner_name="My Group",
                category=category,
            )
            res = classify_asset(asset, set(), nuke_cfg)
            self.assertEqual(res.action, ACTION_CLEAN_IMMEDIATELY, f"Failed group nuke for {type_name}")
            self.assertIn("group nuke", res.reason.lower())

        # Without nuke_groups, clean group Shirt goes to manual visual review
        shirt = _make_asset(asset_id=2099, is_group_owned=True, owner_type="Group", owner_id=555, owner_name="My Group")
        self.assertEqual(classify_asset(shirt, set()).action, ACTION_MANUAL_VISUAL_REVIEW)

    def test_personal_keyword_flagging_and_word_boundaries(self) -> None:
        flagged_samples = [
            "Nike Tech Fleece",
            "LV Monogram Bag",
            "OffWhite Hoodie",
            "DC Comics Cape",
            "Naruto Akatsuki Cloak",
            "Fortnite Llama Decal",
            "Spiderman Web Shirt",
            "Roblox Dominus Hood",
            "Hello Kitty Sanrio Tee",
            "Jujutsu Kaisen Gojo Aura",
        ]
        for idx, title in enumerate(flagged_samples):
            asset = _make_asset(
                asset_id=3000 + idx,
                name=title,
                created="2026-11-01T00:00:00Z",
                is_group_owned=False,
            )
            res = classify_asset(asset, set())
            self.assertEqual(res.action, ACTION_CLEAN_IMMEDIATELY, f"Expected keyword flag for {title!r}")
            self.assertTrue(len(res.matched_keywords) >= 1)

        # Custom extra_keywords support
        custom_cfg = ScrubConfig(extra_keywords=("AcmeBrand",))
        custom_asset = _make_asset(asset_id=3999, name="AcmeBrand Hoodie", created="2026-11-01T00:00:00Z")
        self.assertEqual(classify_asset(custom_asset, set(), custom_cfg).action, ACTION_CLEAN_IMMEDIATELY)

        # Ensure short tokens \blv\b and \bdc\b do not false-positive inside normal words
        self.assertEqual(match_risky_keywords("Silver Velvet Podcast Medical"), [])

    def test_personal_age_cutoff_vs_manual_visual_review_and_keep(self) -> None:
        cfg_with_cutoff = ScrubConfig(older_than_year=2026)
        old_benign = _make_asset(
            asset_id=4001,
            name="Blue Stripes",
            created="2025-12-31T23:59:59Z",
            is_group_owned=False,
        )
        # With older_than_year=2026 -> CLEAN_IMMEDIATELY; without cutoff -> MANUAL_VISUAL_REVIEW
        self.assertEqual(classify_asset(old_benign, set(), cfg_with_cutoff).action, ACTION_CLEAN_IMMEDIATELY)
        self.assertEqual(classify_asset(old_benign, set()).action, ACTION_MANUAL_VISUAL_REVIEW)

        # Unflagged visual assets -> MANUAL_VISUAL_REVIEW
        for tid, tname, cat in [
            (11, "Shirt", "classic_clothing"),
            (12, "Pants", "classic_clothing"),
            (2, "T-Shirt", "classic_clothing"),
            (13, "Decal", "dev_asset"),
            (1, "Image", "dev_asset"),
        ]:
            visual_asset = _make_asset(
                asset_id=4100 + tid,
                asset_type_id=tid,
                asset_type_name=tname,
                name="Clean Abstract Pattern",
                created="2026-06-15T00:00:00Z",
                is_group_owned=False,
                category=cat,
            )
            self.assertEqual(classify_asset(visual_asset, set(), cfg_with_cutoff).action, ACTION_MANUAL_VISUAL_REVIEW)

        # Non-visual dev asset (Model) with no keyword hit -> KEEP
        model_asset = _make_asset(
            asset_id=4200,
            asset_type_id=10,
            asset_type_name="Model",
            name="Wooden Bench",
            created="2026-06-15T00:00:00Z",
            is_group_owned=False,
            category="dev_asset",
        )
        self.assertEqual(classify_asset(model_asset, set(), cfg_with_cutoff).action, ACTION_KEEP)

        # Archived asset -> ALREADY_ARCHIVED
        archived = _make_asset(asset_id=4300, is_archived=True)
        self.assertEqual(classify_asset(archived, set()).action, ACTION_ALREADY_ARCHIVED)

    def test_dry_run_makes_zero_mutating_requests(self) -> None:
        state = StateStore(None)
        client = RobloxClient(FAKE_COOKIE, read_delay=0, write_delay=0)
        client.request = mock.MagicMock()
        account = AccountInfo(user_id=42, username="Owner", display_name="Owner")
        engine = ExecutionEngine(client, state, account, dry_run=True)

        asset = _make_asset(asset_id=4400, name="Nike Hoodie")
        cls = classify_asset(asset, set())
        status = engine.process_asset(asset, cls)
        self.assertEqual(status, STATUS_DRY_RUN_PREVIEW)
        client.request.assert_not_called()


class TestExecutionOrderingAndFallbacks(unittest.TestCase):
    """Tests for strict wipe-before-offsale/delist ordering and 180-day/archive fallbacks."""

    def test_strict_execution_ordering_classic_clothing(self) -> None:
        call_log: list[tuple[str, str, dict | None]] = []

        def fake_request(method: str, url: str, **kwargs: object):
            call_log.append((method, url, kwargs.get("json")))
            return mock.MagicMock(ok=True, status=200, data={}, error="", blocked_challenge=False, headers={})

        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(Path(tmp) / "state.json")
            client = RobloxClient(FAKE_COOKIE, read_delay=0, write_delay=0)
            client.request = fake_request  # type: ignore[assignment]
            account = AccountInfo(user_id=1, username="User1", display_name="User1")
            engine = ExecutionEngine(client, state, account)

            asset = _make_asset(
                asset_id=5001,
                asset_type_id=11,
                asset_type_name="Shirt",
                name="Nike Hoodie",
                created="2024-01-01T00:00:00Z",
                is_ge_180_days=True,
                unlock_date_180d="2024-06-29",
                category="classic_clothing",
            )
            cls = ClassificationResult(action=ACTION_CLEAN_IMMEDIATELY, reason="Risky keyword", matched_keywords=["Nike"])
            status = engine.process_asset(asset, cls)

            self.assertEqual(status, STATUS_ARCHIVED_MARKETPLACE)
            self.assertEqual(len(call_log), 3)
            # 1. Metadata wipe FIRST
            self.assertEqual(call_log[0][0], "PATCH")
            self.assertIn("/v1/assets/5001", call_log[0][1])
            self.assertEqual(call_log[0][2]["name"], ".")
            self.assertEqual(call_log[0][2]["description"], "")
            self.assertFalse(call_log[0][2]["isCopyingAllowed"])
            self.assertFalse(call_log[0][2]["enableComments"])
            # 2. Off-sale SECOND
            self.assertEqual(call_log[1][0], "PATCH")
            self.assertIn("/v1/assets/5001", call_log[1][1])
            self.assertEqual(call_log[1][2]["isForSale"], False)
            # 3. Archive / Delist THIRD
            self.assertIn("archive", call_log[2][1])

    def test_strict_execution_ordering_dev_asset_and_blocked_archive_fallback(self) -> None:
        call_log: list[tuple[str, str, dict | None]] = []

        def fake_request(method: str, url: str, **kwargs: object):
            call_log.append((method, url, kwargs.get("json")))
            if "archive" in url:
                return mock.MagicMock(
                    ok=False,
                    status=400,
                    data={"errors": [{"message": "Legacy asset cannot be archived"}]},
                    error="Legacy asset cannot be archived",
                    blocked_challenge=False,
                    headers={},
                )
            return mock.MagicMock(ok=True, status=200, data={}, error="", blocked_challenge=False, headers={})

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = StateStore(root / "state.json")
            client = RobloxClient(FAKE_COOKIE, read_delay=0, write_delay=0)
            client.request = fake_request  # type: ignore[assignment]
            account = AccountInfo(user_id=1, username="User1", display_name="User1")
            engine = ExecutionEngine(client, state, account)

            decal = _make_asset(
                asset_id=5002,
                asset_type_id=13,
                asset_type_name="Decal",
                name="Gucci Pattern",
                category="dev_asset",
            )
            cls = ClassificationResult(action=ACTION_CLEAN_IMMEDIATELY, reason="100% group nuke", matched_keywords=["Gucci"])
            status = engine.process_asset(decal, cls)

            self.assertEqual(status, STATUS_WIPED_BLOCKED_ARCHIVE)
            self.assertEqual(call_log[0][0], "PATCH")
            self.assertEqual(call_log[0][2]["name"], ".")
            self.assertIn("archive", call_log[1][1])
            self.assertIn("5002", state.data["support_removal_items"])

            reports = write_all_reports(state.data, root)
            support_text = reports["support_removal_request"].read_text(encoding="utf-8")
            self.assertIn("5002", support_text)
            self.assertIn("https://create.roblox.com/store/asset/5002", support_text)

    def test_under_180_day_and_api_age_lock_fallback_to_support_request(self) -> None:
        now = datetime(2026, 12, 12, tzinfo=timezone.utc)
        age_days, is_ge_180, unlock_date = compute_age_fields("2026-10-01T00:00:00Z", now=now)
        self.assertFalse(is_ge_180)
        self.assertEqual(unlock_date, "2027-03-30")
        self.assertEqual(age_days, 72)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = StateStore(root / "state.json")
            client = RobloxClient(FAKE_COOKIE, read_delay=0, write_delay=0)

            def fake_request(method: str, url: str, **kwargs: object):
                if "delist-item" in url or "archive" in url:
                    return mock.MagicMock(
                        ok=False,
                        status=400,
                        data={"errors": [{"message": "Item cannot be delisted yet, must be 180 days old"}]},
                        error="Item cannot be delisted yet, must be 180 days old",
                        blocked_challenge=False,
                        headers={},
                    )
                return mock.MagicMock(ok=True, status=200, data={}, error="", blocked_challenge=False, headers={})

            client.request = fake_request  # type: ignore[assignment]
            account = AccountInfo(user_id=7, username="Alt7", display_name="Alt7")
            engine = ExecutionEngine(client, state, account)

            # Case A: Known < 180 days locally
            young_shirt = _make_asset(
                asset_id=6001,
                asset_type_id=11,
                asset_type_name="Shirt",
                name="Group Shirt",
                created="2026-10-01T00:00:00Z",
                is_group_owned=True,
                owner_type="Group",
                owner_id=99,
                owner_name="Group99",
                age_days=age_days,
                is_ge_180_days=False,
                unlock_date_180d=unlock_date,
            )
            st_young = engine.process_asset(
                young_shirt,
                ClassificationResult(action=ACTION_CLEAN_IMMEDIATELY, reason="100% group nuke", matched_keywords=[]),
            )
            self.assertEqual(st_young, STATUS_OFFSALE_WIPED_PENDING_180D)

            # Case B: Marked >= 180 days locally, but Roblox API returns age-lock error
            edge_pants = _make_asset(
                asset_id=6002,
                asset_type_id=12,
                asset_type_name="Pants",
                name="Edge Pants",
                created="2026-06-15T00:00:00Z",
                is_ge_180_days=True,
                unlock_date_180d="2026-12-12",
            )
            st_edge = engine.process_asset(
                edge_pants,
                ClassificationResult(action=ACTION_CLEAN_IMMEDIATELY, reason="100% group nuke", matched_keywords=[]),
            )
            self.assertEqual(st_edge, STATUS_OFFSALE_WIPED_PENDING_180D)

            reports = write_all_reports(state.data, root)
            support_text = reports["support_removal_request"].read_text(encoding="utf-8")
            self.assertIn("6001", support_text)
            self.assertIn("2027-03-30", support_text)
            self.assertIn("6002", support_text)
            self.assertIn("2026-12-12", support_text)
            self.assertIn("https://www.roblox.com/catalog/6001", support_text)


class TestClientResilienceAndChallengeHandling(unittest.TestCase):
    """Tests for 403 CSRF refresh, 429 backoff, and BLOCKED_CHALLENGE non-looping."""

    def test_403_csrf_refresh_retries_once_and_succeeds(self) -> None:
        session = mock.MagicMock()
        session.headers = {}
        session.request.side_effect = [
            _mock_http_response(403, {"message": "Token Validation Failed"}, headers={"x-csrf-token": "fresh-csrf-xyz"}),
            _mock_http_response(200, {"updated": True}),
        ]

        client = RobloxClient(FAKE_COOKIE, read_delay=0, write_delay=0, session=session)
        resp = client.patch("https://develop.roblox.com/v1/assets/123", json={"name": "."})
        self.assertTrue(resp.ok)
        self.assertEqual(resp.status, 200)
        self.assertEqual(session.request.call_count, 2)
        second_call_headers = session.request.call_args_list[1].kwargs["headers"]
        self.assertEqual(second_call_headers["x-csrf-token"], "fresh-csrf-xyz")

    def test_429_backoff_respects_retry_after_and_succeeds(self) -> None:
        session = mock.MagicMock()
        session.headers = {}
        session.request.side_effect = [
            _mock_http_response(429, {"message": "Too Many Requests"}, headers={"Retry-After": "1.5"}),
            _mock_http_response(200, {"ok": True}),
        ]

        with mock.patch("scrubber.client.time.sleep") as mock_sleep:
            client = RobloxClient(FAKE_COOKIE, read_delay=0, write_delay=0, session=session)
            resp = client.get("https://users.roblox.com/v1/users/authenticated")
            self.assertTrue(resp.ok)
            self.assertEqual(session.request.call_count, 2)
            mock_sleep.assert_called_with(1.5)

    def test_blocked_challenge_returns_without_looping_and_continues_batch(self) -> None:
        session = mock.MagicMock()
        session.headers = {}
        session.request.side_effect = [
            # Asset 1 hits rblx-challenge-id header
            _mock_http_response(
                403,
                {"errors": [{"code": 0, "message": "Challenge is required"}]},
                headers={"rblx-challenge-id": "chal-1", "rblx-challenge-type": "twostepverification"},
            ),
            # Asset 2 succeeds (metadata wipe)
            _mock_http_response(200, {}),
            # Asset 2 archive succeeds
            _mock_http_response(200, {}),
        ]

        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(Path(tmp) / "state.json")
            client = RobloxClient(FAKE_COOKIE, read_delay=0, write_delay=0, session=session)
            account = AccountInfo(user_id=9, username="User9", display_name="User9")
            engine = ExecutionEngine(client, state, account)

            a1 = _make_asset(asset_id=7001, asset_type_id=13, asset_type_name="Decal", category="dev_asset")
            a2 = _make_asset(asset_id=7002, asset_type_id=13, asset_type_name="Decal", category="dev_asset")
            cls = ClassificationResult(action=ACTION_CLEAN_IMMEDIATELY, reason="100% group nuke", matched_keywords=[])

            s1 = engine.process_asset(a1, cls)
            s2 = engine.process_asset(a2, cls)

            self.assertEqual(s1, STATUS_BLOCKED_CHALLENGE)
            self.assertEqual(s2, STATUS_ARCHIVED_DEV_ASSET)
            self.assertEqual(session.request.call_count, 3)

    def test_blocked_challenge_body_marker_blocksession(self) -> None:
        session = mock.MagicMock()
        session.headers = {}
        session.request.return_value = _mock_http_response(
            403,
            {"errors": [{"code": 10, "message": "blocksession required"}]},
        )
        client = RobloxClient(FAKE_COOKIE, read_delay=0, write_delay=0, session=session)
        resp = client.post("https://itemconfiguration.roblox.com/v1/delist-item", json={"itemTargetId": 1})
        self.assertFalse(resp.ok)
        self.assertTrue(resp.blocked_challenge)
        self.assertEqual(session.request.call_count, 1)

    def test_get_authenticated_user_returns_account_info(self) -> None:
        session = mock.MagicMock()
        session.headers = {}
        session.request.return_value = _mock_http_response(
            200,
            {"id": 123456, "name": "TestAccount", "displayName": "Test Account"},
        )
        client = RobloxClient(FAKE_COOKIE, read_delay=0, write_delay=0, session=session)
        acc = client.get_authenticated_user()
        self.assertIsNotNone(acc)
        assert acc is not None
        self.assertEqual(acc.user_id, 123456)
        self.assertEqual(acc.username, "TestAccount")
        self.assertEqual(acc.display_name, "Test Account")

    def test_http_500_unknown_message_does_not_trigger_age_lock_and_gamepass_uses_multipart(self) -> None:
        from scrubber.executor import _looks_like_age_lock
        from scrubber.client import ApiResponse

        resp_500 = ApiResponse(
            ok=False,
            status=500,
            data={"errors": [{"code": 0, "message": "Unknown"}]},
            error="[0] Unknown",
        )
        self.assertFalse(_looks_like_age_lock(resp_500))

        session = mock.MagicMock()
        session.headers = {}
        session.request.return_value = _mock_http_response(200, {})
        with tempfile.TemporaryDirectory() as tmp:
            state = StateStore(Path(tmp) / "state.json")
            client = RobloxClient(FAKE_COOKIE, read_delay=0, write_delay=0, session=session)
            account = AccountInfo(user_id=9, username="User9", display_name="User9")
            engine = ExecutionEngine(client, state, account)
            uni = _make_universe(universe_id=500, gamepasses=[{"id": 600, "name": "Old Pass"}])
            st = engine._process_gamepass(
                uni.gamepasses[0],
                uni,
                ClassificationResult(action=ACTION_CLEAN_IMMEDIATELY, reason="cleanup", matched_keywords=[]),
            )
            self.assertEqual(st, STATUS_PRIVATED_WIPED)
            call_kwargs = session.request.call_args.kwargs
            self.assertIsNotNone(call_kwargs.get("files"))
            self.assertEqual(call_kwargs["files"]["name"], (None, "."))
            self.assertEqual(call_kwargs["files"]["isForSale"], (None, "false"))


class TestCookieSecurityAndReports(unittest.TestCase):
    """Tests for zero cookie leakage and secure_delete_cookie_file byte-overwrite."""

    def test_zero_cookie_leakage_across_stdout_state_and_reports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cookie_file = root / "temp_cookies.txt"
            cookie_file.write_text(
                f"alt1={FAKE_COOKIE}\n\"{FAKE_COOKIE_2}\"\n",
                encoding="utf-8",
            )
            # Also create support_removal_request.txt to ensure find_cookie_file ignores it
            (root / "support_removal_request.txt").write_text("unrelated", encoding="utf-8")

            found = find_cookie_file(root)
            self.assertEqual(found, cookie_file)
            tokens = extract_cookies_from_file(found)
            self.assertEqual(tokens, [FAKE_COOKIE, FAKE_COOKIE_2])

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                client = RobloxClient(FAKE_COOKIE, read_delay=0, write_delay=0)
                print(repr(client))
                print(str(client))
                print(redact_cookies(f"Error with cookie={FAKE_COOKIE}"))

            stdout_val = buf.getvalue()
            self.assertNotIn(FAKE_COOKIE, stdout_val)
            self.assertNotIn("_|WARNING:-DO-NOT-SHARE-THIS", stdout_val)

            state = StateStore(root / "cleanup_state.json")
            acc = AccountInfo(user_id=55, username="CleanAcc", display_name="CleanAcc")
            asset = _make_asset(
                asset_id=8001,
                asset_type_id=11,
                asset_type_name="Shirt",
                name="Visual 2026 Shirt",
                created="2026-07-01T00:00:00Z",
                thumbnail_url="https://tr.rbxcdn.com/example.png",
            )
            state.add_visual_review_item(asset, acc)
            state.record_asset(asset, acc, status=STATUS_MANUAL_VISUAL_REVIEW, reason=f"leaked? {FAKE_COOKIE}")
            state.record_account(acc, status="PROCESSED", error=f"note {FAKE_COOKIE_2}")
            grp = GroupInfo(
                group_id=321,
                name="Old Group",
                rank=255,
                is_owner=True,
                can_manage_assets=True,
                can_manage_games=True,
                can_manage_group=True,
            )
            state.record_group(grp, acc, status=STATUS_GROUP_CLEANED, description_cleared=True, shout_cleared=True)

            reports = write_all_reports(state.data, root)
            for p in [root / "cleanup_state.json", *reports.values()]:
                content = p.read_text(encoding="utf-8")
                self.assertNotIn("_|WARNING:-DO-NOT-SHARE-THIS", content, f"Cookie prefix leaked in {p.name}")
                self.assertNotIn(FAKE_COOKIE, content)
                self.assertNotIn(FAKE_COOKIE_2, content)

            html_content = reports["manual_visual_review"].read_text(encoding="utf-8")
            self.assertIn("8001", html_content)
            self.assertIn("https://tr.rbxcdn.com/example.png", html_content)

    def test_secure_delete_cookie_file_overwrites_with_zero_bytes_and_unlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cookie_file = Path(tmp) / "cookies_to_shred.txt"
            payload = f"{FAKE_COOKIE}\n{FAKE_COOKIE_2}\n".encode("utf-8")
            cookie_file.write_bytes(payload)
            expected_len = len(payload)

            observed_bytes_before_unlink: list[bytes] = []
            real_unlink = os.unlink

            def spy_unlink(path: object, *args: object, **kwargs: object) -> None:
                observed_bytes_before_unlink.append(Path(path).read_bytes())
                real_unlink(path, *args, **kwargs)

            with mock.patch("scrubber.client.os.unlink", side_effect=spy_unlink) as mock_unlink:
                result = secure_delete_cookie_file(cookie_file)

            self.assertTrue(result)
            self.assertFalse(cookie_file.exists())
            mock_unlink.assert_called_once()
            self.assertEqual(len(observed_bytes_before_unlink), 1)
            self.assertEqual(observed_bytes_before_unlink[0], b"\x00" * expected_len)


if __name__ == "__main__":
    unittest.main()
