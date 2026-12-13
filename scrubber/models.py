"""Shared dataclasses and constants for the Roblox account cleaner."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

ACTION_CLEAN_IMMEDIATELY = "CLEAN_IMMEDIATELY"
ACTION_PROTECTED_SKIP = "PROTECTED_SKIP"
ACTION_MANUAL_VISUAL_REVIEW = "MANUAL_VISUAL_REVIEW"
ACTION_ALREADY_ARCHIVED = "ALREADY_ARCHIVED"
ACTION_KEEP = "KEEP"

VALID_ACTIONS = frozenset({
    ACTION_CLEAN_IMMEDIATELY,
    ACTION_PROTECTED_SKIP,
    ACTION_MANUAL_VISUAL_REVIEW,
    ACTION_ALREADY_ARCHIVED,
    ACTION_KEEP,
})

VALID_CATEGORIES = frozenset({
    "classic_clothing",
    "avatar_item",
    "dev_asset",
    "",
})


@dataclass
class AccountInfo:
    """Authenticated Roblox user identity."""

    user_id: int
    username: str
    display_name: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class GroupInfo:
    """Roblox group and management permissions for the authenticated user."""

    group_id: int
    name: str
    rank: int
    is_owner: bool
    can_manage_assets: bool
    can_manage_games: bool
    can_manage_group: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AssetRecord:
    """Discovered Roblox asset or marketplace item."""

    asset_id: int
    asset_type_id: int
    asset_type_name: str
    name: str
    description: str
    created: str | None
    is_for_sale: bool | None
    price: int | None
    is_archived: bool
    owner_type: str
    owner_id: int
    owner_name: str
    is_group_owned: bool
    age_days: int | None
    is_ge_180_days: bool
    unlock_date_180d: str | None
    thumbnail_url: str | None = None
    category: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class UniverseRecord:
    """Discovered Roblox experience (universe) and nested sub-resources."""

    universe_id: int
    root_place_id: int | None
    name: str
    description: str
    created: str | None
    is_active: bool
    owner_type: str
    owner_id: int
    owner_name: str
    is_group_owned: bool
    places: list[dict[str, Any]]
    badges: list[dict[str, Any]]
    gamepasses: list[dict[str, Any]]
    icon_url: str | None = None
    media: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ClassificationResult:
    """Outcome of classifying an asset, universe, badge, or gamepass."""

    action: str
    reason: str
    matched_keywords: list[str]
    protected: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
