"""Exhaustive cursor-paginated Roblox asset, group, and universe discovery."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from scrubber.client import RobloxClient
from scrubber.classifier import parse_iso_datetime
from scrubber.models import AccountInfo, AssetRecord, GroupInfo, UniverseRecord

CLASSIC_CLOTHING_TYPES: dict[int, str] = {
    11: "Shirt",
    12: "Pants",
    2: "T-Shirt",
}

AVATAR_ITEM_TYPES: dict[int, str] = {
    8: "Hat",
    41: "HairAccessory",
    42: "FaceAccessory",
    43: "NeckAccessory",
    44: "ShoulderAccessory",
    45: "FrontAccessory",
    46: "BackAccessory",
    47: "WaistAccessory",
    64: "TShirtAccessory",
    65: "ShirtAccessory",
    66: "PantsAccessory",
    67: "JacketAccessory",
    68: "SweaterAccessory",
    69: "ShortsAccessory",
    70: "LeftShoeAccessory",
    71: "RightShoeAccessory",
    72: "DressSkirtAccessory",
    76: "EyebrowAccessory",
    77: "EyelashAccessory",
    19: "Gear",
    17: "Head",
    18: "Face",
}

DEV_ASSET_TYPES: dict[int, str] = {
    13: "Decal",
    1: "Image",
    3: "Audio",
    10: "Model",
    4: "Mesh",
    40: "MeshPart",
    62: "Video",
    24: "Animation",
}

ALL_ASSET_TYPE_NAMES: dict[int, str] = {
    **CLASSIC_CLOTHING_TYPES,
    **AVATAR_ITEM_TYPES,
    **DEV_ASSET_TYPES,
}

# Exact string enum names expected by itemconfiguration /v1/creations/get-assets
ASSET_TYPE_API_NAMES: dict[int, str] = {
    **{k: v for k, v in ALL_ASSET_TYPE_NAMES.items()},
    2: "TShirt",
}


def compute_age_fields(
    created: str | None,
    now: datetime | None = None,
) -> tuple[int | None, bool, str | None]:
    """Compute (age_days, is_ge_180_days, unlock_date_180d) from an ISO creation date."""
    created_dt = parse_iso_datetime(created)
    if created_dt is None:
        return None, False, None

    ref_now = now if now is not None else datetime.now(timezone.utc)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)

    delta = ref_now - created_dt
    age_days = max(0, delta.days)
    unlock_dt = created_dt + timedelta(days=180)
    is_ge_180 = delta >= timedelta(days=180)
    unlock_date_str = unlock_dt.date().isoformat()
    return age_days, is_ge_180, unlock_date_str


def _chunked(items: list[int], size: int) -> Iterable[list[int]]:
    for idx in range(0, len(items), size):
        yield items[idx : idx + size]


def discover_managed_groups(client: RobloxClient, account: AccountInfo) -> list[GroupInfo]:
    """Discover all groups where the authenticated account is owner or holds management rights."""
    resp = client.get(
        f"https://groups.roblox.com/v2/users/{account.user_id}/groups/roles",
        params={
            "includeLocked": "true",
            "includeNotificationPreferences": "false",
            "discoveryType": 0,
        },
    )
    if not resp.ok or not isinstance(resp.data, dict):
        return []

    groups: list[GroupInfo] = []
    for entry in resp.data.get("data") or []:
        if not isinstance(entry, dict):
            continue
        group_obj = entry.get("group") or {}
        role_obj = entry.get("role") or {}
        group_id = group_obj.get("id")
        if group_id is None:
            continue
        group_id = int(group_id)
        group_name = str(group_obj.get("name") or f"Group {group_id}")
        rank = int(role_obj.get("rank") or 0)
        is_owner = rank == 255

        can_manage_assets = is_owner
        can_manage_games = is_owner
        can_manage_group = is_owner

        mem_resp = client.get(
            f"https://groups.roblox.com/v1/groups/{group_id}/membership",
            params={"includeNotificationPreferences": "false"},
        )
        if mem_resp.ok and isinstance(mem_resp.data, dict):
            mdata = mem_resp.data
            user_role = (mdata.get("userRole") or {}).get("role") or {}
            if user_role.get("rank") is not None:
                rank = int(user_role["rank"])
            is_owner = bool(mdata.get("isOwner")) or rank == 255

            perms = mdata.get("permissions") or {}
            econ = perms.get("groupEconomyPermissions") or {}
            posts = perms.get("groupPostsPermissions") or {}
            mgmt = perms.get("groupManagementPermissions") or {}

            can_manage_assets = is_owner or bool(
                econ.get("manageItems")
                or econ.get("createItems")
                or econ.get("manageGroupItems")
            )
            can_manage_games = is_owner or bool(
                econ.get("manageGroupGames")
                or econ.get("addGroupPlaces")
                or mgmt.get("manageGroupGames")
            )
            can_manage_group = is_owner or bool(
                mdata.get("canConfigure")
                or posts.get("postToStatus")
                or mgmt.get("changeDescription")
            )

        if is_owner or can_manage_assets or can_manage_games or can_manage_group:
            groups.append(
                GroupInfo(
                    group_id=group_id,
                    name=group_name,
                    rank=rank,
                    is_owner=is_owner,
                    can_manage_assets=can_manage_assets,
                    can_manage_games=can_manage_games,
                    can_manage_group=can_manage_group,
                )
            )
    return groups


def fetch_catalog_items_details(
    client: RobloxClient,
    asset_ids: list[int],
    chunk_size: int = 50,
) -> dict[int, dict[str, Any]]:
    """Enrich marketplace price, off-sale status, and collectibleItemId via catalog API."""
    catalog_by_id: dict[int, dict[str, Any]] = {}
    unique_ids = list(dict.fromkeys(int(aid) for aid in asset_ids if aid is not None))
    for chunk in _chunked(unique_ids, chunk_size):
        resp = client.post(
            "https://catalog.roblox.com/v1/catalog/items/details",
            json={"items": [{"itemType": 1, "id": aid} for aid in chunk]},
        )
        if not resp.ok or not isinstance(resp.data, dict):
            if not resp.ok:
                print(
                    f"    [discovery] catalog/items/details HTTP {resp.status}: {resp.error}",
                    flush=True,
                )
            continue
        for item in resp.data.get("data") or []:
            if not isinstance(item, dict):
                continue
            item_id = item.get("id")
            if item_id is not None:
                catalog_by_id[int(item_id)] = item
    return catalog_by_id


def fetch_asset_details_batch(
    client: RobloxClient,
    asset_ids: list[int],
    chunk_size: int = 50,
) -> dict[int, dict[str, Any]]:
    """Fetch creation details for asset IDs in chunks of 50 via POST get-asset-details."""
    details: dict[int, dict[str, Any]] = {}
    unique_ids = list(dict.fromkeys(int(aid) for aid in asset_ids if aid is not None))
    for chunk in _chunked(unique_ids, chunk_size):
        resp = client.post(
            "https://itemconfiguration.roblox.com/v1/creations/get-asset-details",
            json={"AssetIds": chunk},
        )
        if not resp.ok or not isinstance(resp.data, list):
            if not resp.ok:
                print(
                    f"    [discovery] get-asset-details HTTP {resp.status}: {resp.error}",
                    flush=True,
                )
            continue
        for item in resp.data:
            if not isinstance(item, dict):
                continue
            aid = item.get("assetId")
            if aid is not None:
                details[int(aid)] = item
    return details


def _paginate_creations_get_assets(
    client: RobloxClient,
    asset_type: str,
    group_id: int | None = None,
    is_archived: bool | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Paginate itemconfiguration get-assets until cursor is null/empty."""
    results: list[dict[str, Any]] = []
    cursor: str | None = None
    seen_cursors: set[str] = set()

    while True:
        params: dict[str, Any] = {
            "assetType": asset_type,
            "limit": limit,
        }
        if group_id is not None:
            params["groupId"] = group_id
        if is_archived is not None:
            params["isArchived"] = "true" if is_archived else "false"
        if cursor:
            params["cursor"] = cursor

        resp = client.get(
            "https://itemconfiguration.roblox.com/v1/creations/get-assets",
            params=params,
        )
        if not resp.ok or not isinstance(resp.data, dict):
            if not resp.ok:
                print(
                    f"    [discovery] get-assets type={asset_type} archived={is_archived} "
                    f"groupId={group_id} -> HTTP {resp.status}: {resp.error}",
                    flush=True,
                )
            break

        for item in resp.data.get("data") or []:
            if isinstance(item, dict):
                results.append(item)

        next_cursor = resp.data.get("nextPageCursor")
        if not next_cursor or next_cursor in seen_cursors:
            break
        seen_cursors.add(next_cursor)
        cursor = str(next_cursor)

    return results


def discover_assets_for_owner(
    client: RobloxClient,
    owner_type: str,
    owner_id: int,
    owner_name: str,
    is_group_owned: bool,
    asset_types: dict[int, str],
    category: str,
) -> list[AssetRecord]:
    """Discover assets of the given types for a user or group."""
    group_id = owner_id if is_group_owned else None
    raw_by_id: dict[int, tuple[int, dict[str, Any], bool]] = {}
    archived_flags = (False,) if category == "avatar_item" else (False, True)

    print(
        f"    [discovery] {owner_type} '{owner_name}' ({owner_id}) [{category}]: "
        f"scanning {len(asset_types)} type(s)...",
        flush=True,
    )

    for type_id, _type_name in asset_types.items():
        api_asset_type = ASSET_TYPE_API_NAMES.get(type_id, _type_name)
        for archived_flag in archived_flags:
            rows = _paginate_creations_get_assets(
                client,
                asset_type=api_asset_type,
                group_id=group_id,
                is_archived=archived_flag,
            )
            for row in rows:
                aid = row.get("assetId")
                if aid is not None:
                    raw_by_id[int(aid)] = (type_id, row, archived_flag)

    if not raw_by_id:
        print(
            f"    [discovery] {owner_type} '{owner_name}' ({owner_id}) [{category}]: 0 asset(s).",
            flush=True,
        )
        return []

    asset_ids = list(raw_by_id.keys())
    print(
        f"    [discovery] {owner_type} '{owner_name}' ({owner_id}) [{category}]: "
        f"{len(asset_ids)} raw asset(s), fetching details...",
        flush=True,
    )
    details_by_id = fetch_asset_details_batch(client, asset_ids, chunk_size=50)
    catalog_by_id = (
        fetch_catalog_items_details(client, asset_ids, chunk_size=50)
        if category in {"classic_clothing", "avatar_item"}
        else {}
    )

    records: list[AssetRecord] = []
    for asset_id, (type_id, raw, archived_hint) in raw_by_id.items():
        detail = details_by_id.get(asset_id, {})
        cat = catalog_by_id.get(asset_id, {})

        name = str(detail.get("name") or raw.get("name") or "")
        description = str(detail.get("description") or "")
        created = detail.get("created") or cat.get("itemCreatedUtc") or raw.get("created")
        status_str = str(detail.get("status") or "")

        is_for_sale: bool | None = None
        if "isOffSale" in cat and cat["isOffSale"] is not None:
            is_for_sale = not bool(cat["isOffSale"])
        elif "isForSale" in detail and detail["isForSale"] is not None:
            is_for_sale = bool(detail["isForSale"])
        elif status_str in ("OnSale", "Free"):
            is_for_sale = True
        elif status_str == "OffSale":
            is_for_sale = False

        raw_price = cat.get("price") if "price" in cat else detail.get("price")
        if raw_price is None and status_str == "Free":
            price: int | None = 0
        elif isinstance(raw_price, (int, float)):
            price = int(raw_price)
        else:
            price = None

        is_archived = bool(detail.get("isArchived", raw.get("isArchived", archived_hint)))
        age_days, is_ge_180, unlock_date_180d = compute_age_fields(created)
        type_name = asset_types.get(type_id) or ALL_ASSET_TYPE_NAMES.get(type_id, f"Type {type_id}")

        records.append(
            AssetRecord(
                asset_id=asset_id,
                asset_type_id=type_id,
                asset_type_name=type_name,
                name=name,
                description=description,
                created=str(created) if created else None,
                is_for_sale=is_for_sale,
                price=price,
                is_archived=is_archived,
                owner_type=owner_type,
                owner_id=owner_id,
                owner_name=owner_name,
                is_group_owned=is_group_owned,
                age_days=age_days,
                is_ge_180_days=is_ge_180,
                unlock_date_180d=unlock_date_180d,
                thumbnail_url=None,
                category=category,
            )
        )
    return records


def discover_owner_assets(
    client: RobloxClient,
    owner_type: str,
    owner_id: int,
    owner_name: str,
    is_group_owned: bool,
) -> list[AssetRecord]:
    """Discover classic clothing, avatar items, and dev assets for a single owner."""
    records_by_id: dict[int, AssetRecord] = {}
    batches: list[tuple[dict[int, str], str]] = [
        (CLASSIC_CLOTHING_TYPES, "classic_clothing"),
        (AVATAR_ITEM_TYPES, "avatar_item"),
        (DEV_ASSET_TYPES, "dev_asset"),
    ]
    for type_map, category in batches:
        found = discover_assets_for_owner(
            client=client,
            owner_type=owner_type,
            owner_id=owner_id,
            owner_name=owner_name,
            is_group_owned=is_group_owned,
            asset_types=type_map,
            category=category,
        )
        for rec in found:
            records_by_id[rec.asset_id] = rec
    return list(records_by_id.values())


def discover_all_assets(
    client: RobloxClient,
    account: AccountInfo,
    groups: list[GroupInfo],
) -> list[AssetRecord]:
    """Discover classic clothing, avatar items, and dev assets for user and managed groups."""
    all_records: dict[int, AssetRecord] = {}
    owners: list[tuple[str, int, str, bool]] = [
        ("User", account.user_id, account.username, False),
    ]
    for grp in groups:
        if grp.is_owner or grp.can_manage_assets:
            owners.append(("Group", grp.group_id, grp.name, True))

    for idx, (owner_type, owner_id, owner_name, is_group) in enumerate(owners, start=1):
        print(
            f"  [discovery] Owner {idx}/{len(owners)}: {owner_type} '{owner_name}' ({owner_id})",
            flush=True,
        )
        for rec in discover_owner_assets(
            client=client,
            owner_type=owner_type,
            owner_id=owner_id,
            owner_name=owner_name,
            is_group_owned=is_group,
        ):
            all_records[rec.asset_id] = rec

    return list(all_records.values())


def fetch_asset_thumbnails(
    client: RobloxClient,
    asset_ids: list[int],
    size: str = "420x420",
    fmt: str = "Png",
    chunk_size: int = 50,
) -> dict[int, str]:
    """Fetch PNG thumbnail URLs for asset IDs in batches."""
    urls: dict[int, str] = {}
    unique_ids = list(dict.fromkeys(int(aid) for aid in asset_ids if aid is not None))
    for chunk in _chunked(unique_ids, chunk_size):
        resp = client.get(
            "https://thumbnails.roblox.com/v1/assets",
            params={
                "assetIds": ",".join(str(aid) for aid in chunk),
                "size": size,
                "format": fmt,
                "isCircular": "false",
            },
        )
        if not resp.ok or not isinstance(resp.data, dict):
            continue
        for item in resp.data.get("data") or []:
            if not isinstance(item, dict):
                continue
            target_id = item.get("targetId")
            image_url = item.get("imageUrl")
            if target_id is not None and image_url:
                urls[int(target_id)] = str(image_url)
    return urls


def _fetch_universe_places(client: RobloxClient, universe_id: int) -> list[dict[str, Any]]:
    places: list[dict[str, Any]] = []
    cursor: str | None = None
    seen: set[str] = set()
    while True:
        params: dict[str, Any] = {"limit": 100}
        if cursor:
            params["cursor"] = cursor
        resp = client.get(f"https://develop.roblox.com/v1/universes/{universe_id}/places", params=params)
        if not resp.ok or not isinstance(resp.data, dict):
            break
        for row in resp.data.get("data") or []:
            if isinstance(row, dict):
                places.append(row)
        next_cursor = resp.data.get("nextPageCursor")
        if not next_cursor or next_cursor in seen:
            break
        seen.add(next_cursor)
        cursor = str(next_cursor)
    return places


def _fetch_universe_badges(client: RobloxClient, universe_id: int) -> list[dict[str, Any]]:
    badges: list[dict[str, Any]] = []
    cursor: str | None = None
    seen: set[str] = set()
    while True:
        params: dict[str, Any] = {"limit": 100}
        if cursor:
            params["cursor"] = cursor
        resp = client.get(f"https://badges.roblox.com/v1/universes/{universe_id}/badges", params=params)
        if not resp.ok or not isinstance(resp.data, dict):
            break
        for row in resp.data.get("data") or []:
            if isinstance(row, dict):
                badges.append(row)
        next_cursor = resp.data.get("nextPageCursor")
        if not next_cursor or next_cursor in seen:
            break
        seen.add(next_cursor)
        cursor = str(next_cursor)
    return badges


def _fetch_universe_gamepasses(client: RobloxClient, universe_id: int) -> list[dict[str, Any]]:
    gamepasses: list[dict[str, Any]] = []
    cursor: str | None = None
    seen: set[str] = set()
    while True:
        params: dict[str, Any] = {"passView": "Full", "pageSize": 100}
        if cursor:
            params["cursor"] = cursor
        resp = client.get(
            f"https://apis.roblox.com/game-passes/v1/universes/{universe_id}/game-passes",
            params=params,
        )
        if not resp.ok or not isinstance(resp.data, dict):
            break
        items = resp.data.get("gamePasses") or resp.data.get("data") or []
        for row in items:
            if isinstance(row, dict):
                gamepasses.append(row)
        next_token = resp.data.get("nextPageToken") or resp.data.get("nextPageCursor")
        if not next_token or next_token in seen:
            break
        seen.add(next_token)
        cursor = str(next_token)
    return gamepasses


def _fetch_universe_media(client: RobloxClient, universe_id: int) -> list[dict[str, Any]]:
    media: list[dict[str, Any]] = []
    thumb_resp = client.get(
        "https://thumbnails.roblox.com/v1/games/multiget/thumbnails",
        params={
            "universeIds": str(universe_id),
            "countPerUniverse": 10,
            "size": "768x432",
            "format": "Png",
        },
    )
    if thumb_resp.ok and isinstance(thumb_resp.data, dict):
        for entry in thumb_resp.data.get("data") or []:
            if not isinstance(entry, dict):
                continue
            for item in entry.get("thumbnails") or []:
                if isinstance(item, dict):
                    media.append(item)

    v2_resp = client.get(f"https://games.roblox.com/v2/games/{universe_id}/media")
    if v2_resp.ok and isinstance(v2_resp.data, dict):
        existing_targets = {m.get("targetId") for m in media if m.get("targetId") is not None}
        for row in v2_resp.data.get("data") or []:
            if isinstance(row, dict):
                tid = row.get("imageId") or row.get("assetId") or row.get("targetId")
                if tid is None or tid not in existing_targets:
                    media.append(row)
    return media


def _fetch_universe_icons(client: RobloxClient, universe_ids: list[int]) -> dict[int, str]:
    icons: dict[int, str] = {}
    unique_ids = list(dict.fromkeys(int(uid) for uid in universe_ids if uid is not None))
    for chunk in _chunked(unique_ids, 50):
        resp = client.get(
            "https://thumbnails.roblox.com/v1/games/icons",
            params={
                "universeIds": ",".join(str(uid) for uid in chunk),
                "size": "512x512",
                "format": "Png",
                "isCircular": "false",
            },
        )
        if not resp.ok or not isinstance(resp.data, dict):
            continue
        for item in resp.data.get("data") or []:
            if not isinstance(item, dict):
                continue
            uid = item.get("targetId")
            url = item.get("imageUrl")
            if uid is not None and url:
                icons[int(uid)] = str(url)
    return icons


def _paginate_develop_universes(client: RobloxClient, url: str) -> list[dict[str, Any]]:
    universes: list[dict[str, Any]] = []
    for archived_flag in ("false", "true"):
        cursor: str | None = None
        seen: set[str] = set()
        while True:
            params: dict[str, Any] = {
                "isArchived": archived_flag,
                "limit": 100,
                "sortOrder": "Asc",
            }
            if cursor:
                params["cursor"] = cursor
            resp = client.get(url, params=params)
            if not resp.ok or not isinstance(resp.data, dict):
                break
            for row in resp.data.get("data") or []:
                if isinstance(row, dict):
                    universes.append(row)
            next_cursor = resp.data.get("nextPageCursor")
            if not next_cursor or next_cursor in seen:
                break
            seen.add(next_cursor)
            cursor = str(next_cursor)
    return universes


def _paginate_games_v2(client: RobloxClient, url: str) -> list[dict[str, Any]]:
    universes: list[dict[str, Any]] = []
    cursor: str | None = None
    seen: set[str] = set()
    while True:
        params: dict[str, Any] = {"accessFilter": 2, "limit": 50}
        if cursor:
            params["cursor"] = cursor
        resp = client.get(url, params=params)
        if not resp.ok or not isinstance(resp.data, dict):
            break
        for row in resp.data.get("data") or []:
            if isinstance(row, dict):
                universes.append(row)
        next_cursor = resp.data.get("nextPageCursor")
        if not next_cursor or next_cursor in seen:
            break
        seen.add(next_cursor)
        cursor = str(next_cursor)
    return universes


def discover_universes(
    client: RobloxClient,
    account: AccountInfo,
    groups: list[GroupInfo],
) -> list[UniverseRecord]:
    """Discover all personal and group universes (public + private) and nested resources."""
    raw_by_id: dict[int, tuple[dict[str, Any], str, int, str, bool]] = {}

    for row in _paginate_develop_universes(client, "https://develop.roblox.com/v1/user/universes"):
        uid = row.get("id")
        if uid is not None:
            raw_by_id[int(uid)] = (row, "User", account.user_id, account.username, False)

    for row in _paginate_games_v2(client, f"https://games.roblox.com/v2/users/{account.user_id}/games"):
        uid = row.get("id")
        if uid is not None and int(uid) not in raw_by_id:
            raw_by_id[int(uid)] = (row, "User", account.user_id, account.username, False)

    for grp in groups:
        if not (grp.is_owner or grp.can_manage_games):
            continue
        for row in _paginate_develop_universes(
            client, f"https://develop.roblox.com/v1/groups/{grp.group_id}/universes"
        ):
            uid = row.get("id")
            if uid is not None:
                raw_by_id[int(uid)] = (row, "Group", grp.group_id, grp.name, True)
        for row in _paginate_games_v2(client, f"https://games.roblox.com/v2/groups/{grp.group_id}/games"):
            uid = row.get("id")
            if uid is not None and int(uid) not in raw_by_id:
                raw_by_id[int(uid)] = (row, "Group", grp.group_id, grp.name, True)

    if not raw_by_id:
        return []

    icons = _fetch_universe_icons(client, list(raw_by_id.keys()))
    records: list[UniverseRecord] = []
    total_universes = len(raw_by_id)
    print(f"    [discovery] Fetching sub-resources for {total_universes} universe(s)...", flush=True)

    for idx, (uid, (row, owner_type, owner_id, owner_name, is_group_owned)) in enumerate(
        raw_by_id.items(), start=1
    ):
        if idx == 1 or idx % 20 == 0 or idx == total_universes:
            print(f"    [discovery] Universe {idx}/{total_universes} (id={uid})...", flush=True)
        root_place_raw = row.get("rootPlaceId")
        if root_place_raw is None and isinstance(row.get("rootPlace"), dict):
            root_place_raw = row["rootPlace"].get("id")
        root_place_id = int(root_place_raw) if root_place_raw is not None else None

        places = _fetch_universe_places(client, uid)
        badges = _fetch_universe_badges(client, uid)
        gamepasses = _fetch_universe_gamepasses(client, uid)
        media = _fetch_universe_media(client, uid)

        is_active = bool(row.get("isActive", False))
        if "privacyType" in row and str(row["privacyType"]).lower() == "public":
            is_active = True

        records.append(
            UniverseRecord(
                universe_id=uid,
                root_place_id=root_place_id,
                name=str(row.get("name") or ""),
                description=str(row.get("description") or ""),
                created=str(row["created"]) if row.get("created") else None,
                is_active=is_active,
                owner_type=owner_type,
                owner_id=owner_id,
                owner_name=owner_name,
                is_group_owned=is_group_owned,
                places=places,
                badges=badges,
                gamepasses=gamepasses,
                icon_url=icons.get(uid),
                media=media,
            )
        )

    return records


def collect_protected_asset_ids(universes: list[UniverseRecord], protected_universe_ids: set[int]) -> set[int]:
    """Collect asset IDs associated with protected universes (places, media, badges, gamepasses)."""
    protected_ids: set[int] = set()
    for univ in universes:
        if univ.universe_id not in protected_universe_ids:
            continue
        if univ.root_place_id is not None:
            protected_ids.add(int(univ.root_place_id))
        for place in univ.places:
            pid = place.get("id")
            if pid is not None:
                protected_ids.add(int(pid))
        for item in univ.media:
            for key in ("imageId", "assetId", "targetId", "id"):
                val = item.get(key)
                if val is not None:
                    protected_ids.add(int(val))
        for badge in univ.badges:
            for key in ("iconImageId", "displayIconImageId"):
                val = badge.get(key)
                if val is not None:
                    protected_ids.add(int(val))
        for gp in univ.gamepasses:
            for key in ("iconImageAssetId", "displayIconImageAssetId"):
                val = gp.get(key)
                if val is not None:
                    protected_ids.add(int(val))
    return protected_ids
