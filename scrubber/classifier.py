"""Classification rules for Roblox assets, universes, badges, and gamepasses."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from scrubber.models import (
    ACTION_ALREADY_ARCHIVED,
    ACTION_CLEAN_IMMEDIATELY,
    ACTION_KEEP,
    ACTION_MANUAL_VISUAL_REVIEW,
    ACTION_PROTECTED_SKIP,
    AssetRecord,
    ClassificationResult,
    UniverseRecord,
)

_GROUP_NUKE_ASSET_TYPE_IDS = frozenset({11, 12, 2, 13, 1, 3})
_PERSONAL_VISUAL_ASSET_TYPE_IDS = frozenset({1, 2, 11, 12, 13})
_VISUAL_CATEGORIES = frozenset({"classic_clothing", "avatar_item"})


@dataclass(frozen=True)
class ScrubConfig:
    """Configurable classification rules for general Roblox account & group scrubbing."""

    protected_universe_ids: frozenset[int] = frozenset()
    protected_universe_keywords: tuple[str, ...] = ()
    protect_created_after: str | None = None
    older_than_year: int | None = None
    nuke_groups: bool = False
    extra_keywords: tuple[str, ...] = ()
    clean_non_protected_universes: bool = False

# Ordered list of (canonical label, compiled word-boundary regex)
_RISKY_KEYWORD_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("Nike", re.compile(r"\bnike\b", re.IGNORECASE)),
    ("Adidas", re.compile(r"\badidas\b", re.IGNORECASE)),
    ("Gucci", re.compile(r"\bgucci\b", re.IGNORECASE)),
    ("Supreme", re.compile(r"\bsupreme\b", re.IGNORECASE)),
    ("LV", re.compile(r"\blv\b", re.IGNORECASE)),
    ("Louis Vuitton", re.compile(r"\blouis[\s-]+vuitton\b", re.IGNORECASE)),
    ("Off-White", re.compile(r"\boff[-\s]?white\b", re.IGNORECASE)),
    ("Balenciaga", re.compile(r"\bbalenciaga\b", re.IGNORECASE)),
    ("Bape", re.compile(r"\bbape\b", re.IGNORECASE)),
    ("Chrome Hearts", re.compile(r"\bchrome[\s-]+hearts\b", re.IGNORECASE)),
    ("North Face", re.compile(r"\bnorth[\s-]+face\b", re.IGNORECASE)),
    ("Ralph Lauren", re.compile(r"\bralph[\s-]+lauren\b", re.IGNORECASE)),
    ("Burberry", re.compile(r"\bburberry\b", re.IGNORECASE)),
    ("Prada", re.compile(r"\bprada\b", re.IGNORECASE)),
    ("Jordan", re.compile(r"\bjordan\b", re.IGNORECASE)),
    ("Chanel", re.compile(r"\bchanel\b", re.IGNORECASE)),
    ("Dior", re.compile(r"\bdior\b", re.IGNORECASE)),
    ("Nintendo", re.compile(r"\bnintendo\b", re.IGNORECASE)),
    ("Pokemon", re.compile(r"\bpokemon\b", re.IGNORECASE)),
    ("Mario", re.compile(r"\bmario\b", re.IGNORECASE)),
    ("Disney", re.compile(r"\bdisney\b", re.IGNORECASE)),
    ("Marvel", re.compile(r"\bmarvel\b", re.IGNORECASE)),
    ("DC", re.compile(r"\bdc\b", re.IGNORECASE)),
    ("Star Wars", re.compile(r"\bstar[\s-]+wars\b", re.IGNORECASE)),
    ("Sanrio", re.compile(r"\bsanrio\b", re.IGNORECASE)),
    ("Hello Kitty", re.compile(r"\bhello[\s-]+kitty\b", re.IGNORECASE)),
    ("Naruto", re.compile(r"\bnaruto\b", re.IGNORECASE)),
    ("One Piece", re.compile(r"\bone[\s-]+piece\b", re.IGNORECASE)),
    ("Dragon Ball", re.compile(r"\bdragon[\s-]+ball\b", re.IGNORECASE)),
    ("Bleach", re.compile(r"\bbleach\b", re.IGNORECASE)),
    ("Demon Slayer", re.compile(r"\bdemon[\s-]+slayer\b", re.IGNORECASE)),
    ("JJK", re.compile(r"\bjjk\b", re.IGNORECASE)),
    ("Jujutsu Kaisen", re.compile(r"\bjujutsu[\s-]+kaisen\b", re.IGNORECASE)),
    ("Gojo", re.compile(r"\bgojo\b", re.IGNORECASE)),
    ("Fortnite", re.compile(r"\bfortnite\b", re.IGNORECASE)),
    ("Minecraft", re.compile(r"\bminecraft\b", re.IGNORECASE)),
    ("FNAF", re.compile(r"\bfnaf\b", re.IGNORECASE)),
    ("Sonic", re.compile(r"\bsonic\b", re.IGNORECASE)),
    ("Sega", re.compile(r"\bsega\b", re.IGNORECASE)),
    ("PlayStation", re.compile(r"\bplay[\s-]?station\b", re.IGNORECASE)),
    ("Xbox", re.compile(r"\bxbox\b", re.IGNORECASE)),
    ("Monster", re.compile(r"\bmonster\b", re.IGNORECASE)),
    ("Red Bull", re.compile(r"\bred[\s-]+bull\b", re.IGNORECASE)),
    ("Roblox", re.compile(r"\broblox\b", re.IGNORECASE)),
    ("Bloxy", re.compile(r"\bbloxy\b", re.IGNORECASE)),
    ("Spider-Man", re.compile(r"\bspider[-\s]?man\b", re.IGNORECASE)),
    ("Pikachu", re.compile(r"\bpikachu\b", re.IGNORECASE)),
    ("Kuromi", re.compile(r"\bkuromi\b", re.IGNORECASE)),
    ("Luffy", re.compile(r"\bluffy\b", re.IGNORECASE)),
    ("Goku", re.compile(r"\bgoku\b", re.IGNORECASE)),
    ("Yeezy", re.compile(r"\byeezy\b", re.IGNORECASE)),
    ("Stussy", re.compile(r"\bstussy\b", re.IGNORECASE)),
    ("Versace", re.compile(r"\bversace\b", re.IGNORECASE)),
    ("Fendi", re.compile(r"\bfendi\b", re.IGNORECASE)),
    ("Moncler", re.compile(r"\bmoncler\b", re.IGNORECASE)),
    ("Carhartt", re.compile(r"\bcarhartt\b", re.IGNORECASE)),
    ("Vlone", re.compile(r"\bvlone\b", re.IGNORECASE)),
    ("Corteiz", re.compile(r"\bcorteiz\b", re.IGNORECASE)),
    ("Sp5der", re.compile(r"\bsp5der\b", re.IGNORECASE)),
    ("Trapstar", re.compile(r"\btrapstar\b", re.IGNORECASE)),
    ("Gallery Dept", re.compile(r"\bgallery[\s-]+dept\b", re.IGNORECASE)),
    ("Rick Owens", re.compile(r"\brick[\s-]+owens\b", re.IGNORECASE)),
    ("Goyard", re.compile(r"\bgoyard\b", re.IGNORECASE)),
    ("Rolex", re.compile(r"\brolex\b", re.IGNORECASE)),
    ("Ferrari", re.compile(r"\bferrari\b", re.IGNORECASE)),
    ("Porsche", re.compile(r"\bporsche\b", re.IGNORECASE)),
    ("Lamborghini", re.compile(r"\blamborghini\b", re.IGNORECASE)),
    ("Starbucks", re.compile(r"\bstarbucks\b", re.IGNORECASE)),
    ("Coca-Cola", re.compile(r"\bcoca[-\s]?cola\b", re.IGNORECASE)),
    ("Pepsi", re.compile(r"\bpepsi\b", re.IGNORECASE)),
    ("Dominus", re.compile(r"\bdominus\b", re.IGNORECASE)),
    ("Valkyrie", re.compile(r"\bvalkyrie\b", re.IGNORECASE)),
    ("Korblox", re.compile(r"\bkorblox\b", re.IGNORECASE)),
]


def parse_iso_datetime(value: str | None) -> datetime | None:
    """Parse an ISO-8601 timestamp string into a UTC-aware datetime if valid."""
    if not value:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _normalize_text(text: str) -> str:
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def match_risky_keywords(text: str, extra_keywords: tuple[str, ...] | list[str] = ()) -> list[str]:
    """Return deduplicated list of risky brand/IP/trademark keywords in ``text``."""
    normalized = _normalize_text(text)
    if not normalized:
        return []
    matches: list[str] = []
    for label, pattern in _RISKY_KEYWORD_PATTERNS:
        if pattern.search(normalized):
            matches.append(label)
    for raw_kw in extra_keywords:
        kw = str(raw_kw or "").strip()
        if not kw:
            continue
        pattern = re.compile(rf"\b{re.escape(_normalize_text(kw))}\b", re.IGNORECASE)
        if pattern.search(normalized) and kw not in matches:
            matches.append(kw)
    return matches


def is_protected_universe(universe: UniverseRecord, config: ScrubConfig | None = None) -> tuple[bool, str]:
    """Determine whether a universe is protected by ID, creation cutoff, or keyword rules."""
    cfg = config or ScrubConfig()
    if universe.universe_id in cfg.protected_universe_ids:
        return True, f"Protected universe ID: {universe.universe_id}"

    if cfg.protect_created_after:
        cutoff_dt = parse_iso_datetime(cfg.protect_created_after)
        created_dt = parse_iso_datetime(universe.created)
        if cutoff_dt is not None and created_dt is not None and created_dt >= cutoff_dt:
            return True, f"Created on/after {cfg.protect_created_after} (protected window)"

    combined = _normalize_text(f"{universe.name or ''} {universe.description or ''}").lower()
    for raw_kw in cfg.protected_universe_keywords:
        kw = str(raw_kw or "").strip().lower()
        if kw and kw in combined:
            return True, f"Protected universe keyword match: '{kw}'"

    return False, ""


def classify_asset(
    asset: AssetRecord,
    protected_asset_ids: set[int],
    config: ScrubConfig | None = None,
) -> ClassificationResult:
    """Classify a single asset according to protection, group nuke, keyword, and age rules."""
    cfg = config or ScrubConfig()
    if asset.asset_id in protected_asset_ids:
        return ClassificationResult(
            action=ACTION_PROTECTED_SKIP,
            reason="Asset belongs to a protected universe",
            matched_keywords=[],
            protected=True,
        )

    if asset.is_archived:
        return ClassificationResult(
            action=ACTION_ALREADY_ARCHIVED,
            reason="Asset is already archived",
            matched_keywords=[],
            protected=False,
        )

    matched = match_risky_keywords(
        f"{asset.name or ''} {asset.description or ''}",
        extra_keywords=cfg.extra_keywords,
    )
    created_dt = parse_iso_datetime(asset.created)
    is_older_than_cutoff = (
        cfg.older_than_year is not None
        and created_dt is not None
        and created_dt.year < cfg.older_than_year
    )

    if asset.is_group_owned:
        if cfg.nuke_groups and asset.asset_type_id in _GROUP_NUKE_ASSET_TYPE_IDS:
            return ClassificationResult(
                action=ACTION_CLEAN_IMMEDIATELY,
                reason="Group nuke enabled (all classic clothing, decals, images, and audio)",
                matched_keywords=matched,
                protected=False,
            )
        if matched:
            return ClassificationResult(
                action=ACTION_CLEAN_IMMEDIATELY,
                reason=f"Group asset matches risky keywords: {', '.join(matched)}",
                matched_keywords=matched,
                protected=False,
            )
        if is_older_than_cutoff:
            return ClassificationResult(
                action=ACTION_CLEAN_IMMEDIATELY,
                reason=f"Group asset older than {cfg.older_than_year}",
                matched_keywords=[],
                protected=False,
            )
        if asset.category in _VISUAL_CATEGORIES or asset.asset_type_id in _PERSONAL_VISUAL_ASSET_TYPE_IDS:
            return ClassificationResult(
                action=ACTION_MANUAL_VISUAL_REVIEW,
                reason="Unflagged group visual/avatar asset queued for manual visual review",
                matched_keywords=[],
                protected=False,
            )
        return ClassificationResult(
            action=ACTION_KEEP,
            reason="Clean group non-visual asset",
            matched_keywords=[],
            protected=False,
        )

    # Personal asset sweep
    if matched:
        return ClassificationResult(
            action=ACTION_CLEAN_IMMEDIATELY,
            reason=f"Risky keyword match: {', '.join(matched)}",
            matched_keywords=matched,
            protected=False,
        )

    if is_older_than_cutoff:
        return ClassificationResult(
            action=ACTION_CLEAN_IMMEDIATELY,
            reason=f"Personal upload older than {cfg.older_than_year}",
            matched_keywords=[],
            protected=False,
        )

    if asset.asset_type_id in _PERSONAL_VISUAL_ASSET_TYPE_IDS or asset.category in _VISUAL_CATEGORIES:
        return ClassificationResult(
            action=ACTION_MANUAL_VISUAL_REVIEW,
            reason="Unflagged personal visual/clothing asset queued for manual visual review",
            matched_keywords=[],
            protected=False,
        )

    return ClassificationResult(
        action=ACTION_KEEP,
        reason="Clean personal non-visual dev asset",
        matched_keywords=[],
        protected=False,
    )


def classify_universe(universe: UniverseRecord, config: ScrubConfig | None = None) -> ClassificationResult:
    """Classify a universe (experience) as protected, flagged for cleanup, or keep."""
    cfg = config or ScrubConfig()
    protected, prot_reason = is_protected_universe(universe, cfg)
    if protected:
        return ClassificationResult(
            action=ACTION_PROTECTED_SKIP,
            reason=prot_reason,
            matched_keywords=[],
            protected=True,
        )

    matched = match_risky_keywords(
        f"{universe.name or ''} {universe.description or ''}",
        extra_keywords=cfg.extra_keywords,
    )
    if matched:
        return ClassificationResult(
            action=ACTION_CLEAN_IMMEDIATELY,
            reason=f"Universe matches risky keywords: {', '.join(matched)}",
            matched_keywords=matched,
            protected=False,
        )

    created_dt = parse_iso_datetime(universe.created)
    if cfg.older_than_year is not None and created_dt is not None and created_dt.year < cfg.older_than_year:
        return ClassificationResult(
            action=ACTION_CLEAN_IMMEDIATELY,
            reason=f"Universe created before {cfg.older_than_year}",
            matched_keywords=[],
            protected=False,
        )

    if cfg.clean_non_protected_universes:
        return ClassificationResult(
            action=ACTION_CLEAN_IMMEDIATELY,
            reason="Non-protected universe queued for cleanup",
            matched_keywords=[],
            protected=False,
        )

    return ClassificationResult(
        action=ACTION_KEEP,
        reason="Clean universe",
        matched_keywords=[],
        protected=False,
    )


def classify_badge_or_gamepass(
    item: dict[str, Any],
    parent_protected: bool,
    config: ScrubConfig | None = None,
    *,
    parent_cleaned: bool = False,
) -> ClassificationResult:
    """Classify a badge or gamepass based on parent universe protection and metadata."""
    cfg = config or ScrubConfig()
    if parent_protected:
        return ClassificationResult(
            action=ACTION_PROTECTED_SKIP,
            reason="Belongs to a protected universe",
            matched_keywords=[],
            protected=True,
        )

    name = str(item.get("name") or item.get("displayName") or "")
    description = str(item.get("description") or "")
    matched = match_risky_keywords(f"{name} {description}", extra_keywords=cfg.extra_keywords)
    if matched:
        return ClassificationResult(
            action=ACTION_CLEAN_IMMEDIATELY,
            reason=f"Risky keyword match in universe item: {', '.join(matched)}",
            matched_keywords=matched,
            protected=False,
        )

    created_dt = parse_iso_datetime(item.get("created"))
    if cfg.older_than_year is not None and created_dt is not None and created_dt.year < cfg.older_than_year:
        return ClassificationResult(
            action=ACTION_CLEAN_IMMEDIATELY,
            reason=f"Universe item created before {cfg.older_than_year}",
            matched_keywords=[],
            protected=False,
        )

    if parent_cleaned or cfg.clean_non_protected_universes:
        return ClassificationResult(
            action=ACTION_CLEAN_IMMEDIATELY,
            reason="Belongs to universe queued for cleanup",
            matched_keywords=[],
            protected=False,
        )

    return ClassificationResult(
        action=ACTION_KEEP,
        reason="Clean universe item",
        matched_keywords=[],
        protected=False,
    )
