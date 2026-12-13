"""Report generators for cleanup_report.md, support_removal_request.txt, and manual_visual_review.html."""

from __future__ import annotations

import html
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

STATUS_BUCKET_ARCHIVED = frozenset({
    "ARCHIVED_MARKETPLACE",
    "ARCHIVED_DEV_ASSET",
    "ALREADY_ARCHIVED",
})
STATUS_BUCKET_OFFSALE_WIPED = frozenset({
    "OFFSALE_WIPED_PENDING_180D",
    "WIPED_BLOCKED_ARCHIVE",
})
STATUS_BUCKET_PRIVATED = frozenset({"PRIVATED_WIPED"})
STATUS_BUCKET_SKIPPED = frozenset({"PROTECTED_SKIP", "KEEP"})
STATUS_BUCKET_MANUAL = frozenset({"MANUAL_VISUAL_REVIEW"})
STATUS_BUCKET_DRY_RUN = frozenset({"DRY_RUN_PREVIEW"})
STATUS_BUCKET_FAILED = frozenset({"BLOCKED_CHALLENGE", "FAILED"})


def _md_cell(value: Any) -> str:
    """Escape pipes and newlines for clean Markdown table cells."""
    if value is None:
        return "-"
    text = str(value).replace("\r", " ").replace("\n", " ").replace("|", "\\|")
    return text.strip() or "-"


def _asset_urls(item: dict[str, Any]) -> tuple[str, str]:
    """Return (primary_url, creator_hub_url) for an asset item."""
    asset_id = item.get("asset_id")
    category = item.get("category", "")
    creator_url = f"https://create.roblox.com/store/asset/{asset_id}"
    if category in ("classic_clothing", "avatar_item"):
        primary_url = f"https://www.roblox.com/catalog/{asset_id}"
    else:
        primary_url = creator_url
    return primary_url, creator_url


def _format_bucket_table(title: str, rows: list[dict[str, Any]], item_kind_default: str = "Asset") -> list[str]:
    """Build markdown lines for one status bucket table."""
    lines: list[str] = [f"#### {title} ({len(rows)})", ""]
    if not rows:
        lines.append("_None_")
        lines.append("")
        return lines

    lines.append("| Kind | ID | Name | Type | Owner | Status | Unlock Date (180d) | Reason / Notes |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
    for row in rows:
        kind = row.get("_kind", item_kind_default)
        item_id = row.get("asset_id") or row.get("universe_id") or row.get("badge_id") or row.get("gamepass_id") or "-"
        name = _md_cell(row.get("name") or "(unnamed)")
        type_name = _md_cell(row.get("asset_type_name") or kind)
        owner = _md_cell(row.get("owner_name") or row.get("owner_id"))
        status = _md_cell(row.get("status"))
        unlock = _md_cell(row.get("unlock_date_180d"))
        reason_parts = [p for p in (row.get("reason"), row.get("error")) if p]
        reason = _md_cell("; ".join(str(p) for p in reason_parts))
        lines.append(
            f"| {_md_cell(kind)} | {item_id} | {name} | {type_name} | {owner} | `{status}` | {unlock} | {reason} |"
        )
    lines.append("")
    return lines


def _collect_all_items(state: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect normalized records across assets, universes, badges, and gamepasses."""
    items: list[dict[str, Any]] = []
    for asset in state.get("assets", {}).values():
        rec = dict(asset)
        rec["_kind"] = "Asset"
        items.append(rec)
    for uni in state.get("universes", {}).values():
        rec = dict(uni)
        rec["_kind"] = "Universe"
        rec.setdefault("asset_type_name", "Experience")
        items.append(rec)
    for badge in state.get("badges", {}).values():
        rec = dict(badge)
        rec["_kind"] = "Badge"
        rec.setdefault("asset_type_name", "Badge")
        items.append(rec)
    for gp in state.get("gamepasses", {}).values():
        rec = dict(gp)
        rec["_kind"] = "Gamepass"
        rec.setdefault("asset_type_name", "Gamepass")
        items.append(rec)
    return items


def _bucket_items(items: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Partition items into report display buckets."""
    buckets: dict[str, list[dict[str, Any]]] = {
        "Archived": [],
        "Off-Saled + Wiped": [],
        "Privated": [],
        "Skipped / Protected": [],
        "Manual Review": [],
        "Dry-Run Preview (Would Clean)": [],
        "Failed / Blocked": [],
    }
    for item in items:
        status = item.get("status", "")
        if status in STATUS_BUCKET_ARCHIVED:
            buckets["Archived"].append(item)
        elif status in STATUS_BUCKET_OFFSALE_WIPED:
            buckets["Off-Saled + Wiped"].append(item)
        elif status in STATUS_BUCKET_PRIVATED:
            buckets["Privated"].append(item)
        elif status in STATUS_BUCKET_SKIPPED:
            buckets["Skipped / Protected"].append(item)
        elif status in STATUS_BUCKET_MANUAL:
            buckets["Manual Review"].append(item)
        elif status in STATUS_BUCKET_DRY_RUN:
            buckets["Dry-Run Preview (Would Clean)"].append(item)
        else:
            buckets["Failed / Blocked"].append(item)
    return buckets


def write_cleanup_report(state: dict[str, Any], output_path: Path | str = "cleanup_report.md") -> Path:
    """Write cleanup_report.md with per-account and per-group summaries and detailed tables."""
    path = Path(output_path)
    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    accounts = list(state.get("accounts", {}).values())
    groups = list(state.get("groups", {}).values())
    all_items = _collect_all_items(state)
    global_counts = Counter(item.get("status", "UNKNOWN") for item in all_items)
    group_counts = Counter(grp.get("status", "UNKNOWN") for grp in groups)

    lines: list[str] = [
        "# Roblox Account & Group Cleanup Report",
        "",
        f"- **Generated:** {generated_at}",
        f"- **Accounts Processed:** {len(accounts)}",
        f"- **Groups Processed:** {len(groups)}",
        f"- **Total Tracked Items:** {len(all_items)}",
        f"- **Support Removal Queue:** {len(state.get('support_removal_items', {}))}",
        f"- **Manual Visual Review Queue:** {len(state.get('visual_review_items', {}))}",
        "",
        "## Global Summary Counts",
        "",
        "| Status | Count |",
        "| --- | ---: |",
    ]
    for status_name in sorted(global_counts.keys()):
        lines.append(f"| `{status_name}` | {global_counts[status_name]} |")
    if group_counts:
        for status_name in sorted(group_counts.keys()):
            lines.append(f"| Group `{status_name}` | {group_counts[status_name]} |")
    if not global_counts and not group_counts:
        lines.append("| _No items processed_ | 0 |")
    lines.append("")

    # Per-Account Breakdown
    lines.append("## Per-Account Breakdown")
    lines.append("")
    if not accounts:
        lines.append("_No accounts recorded._")
        lines.append("")
    for acc in accounts:
        uid = acc.get("user_id")
        uname = acc.get("username", "unknown")
        dname = acc.get("display_name", uname)
        acc_status = acc.get("status", "PROCESSED")

        acc_items = [
            it for it in all_items
            if it.get("account_user_id") == uid
            or (not it.get("is_group_owned") and it.get("owner_id") == uid)
        ]
        personal_items = [it for it in acc_items if not it.get("is_group_owned")]
        acc_status_counts = Counter(it.get("status", "UNKNOWN") for it in personal_items)

        lines.append(f"### Account: {uname} (`{uid}`)")
        lines.append("")
        lines.append(f"- **Display Name:** {_md_cell(dname)}")
        lines.append(f"- **Account Status:** `{acc_status}`")
        lines.append(f"- **Personal Items Tracked:** {len(personal_items)}")
        if acc.get("error"):
            lines.append(f"- **Account Notes:** {_md_cell(acc.get('error'))}")
        lines.append("")

        if acc_status_counts:
            lines.append("| Status | Count |")
            lines.append("| --- | ---: |")
            for k in sorted(acc_status_counts):
                lines.append(f"| `{k}` | {acc_status_counts[k]} |")
            lines.append("")

        buckets = _bucket_items(personal_items)
        for bucket_name, bucket_rows in buckets.items():
            lines.extend(_format_bucket_table(bucket_name, bucket_rows))

    # Per-Group Breakdown
    lines.append("## Per-Group Breakdown")
    lines.append("")
    if not groups:
        lines.append("_No owned or managed groups recorded._")
        lines.append("")
    for grp in groups:
        gid = grp.get("group_id")
        gname = grp.get("name", f"Group {gid}")
        gstatus = grp.get("status", "UNKNOWN")
        rank = grp.get("rank", "-")
        is_owner = grp.get("is_owner", False)
        desc_cleared = grp.get("description_cleared", False)
        shout_cleared = grp.get("shout_cleared", False)
        note = grp.get("note") or grp.get("error") or ""

        grp_items = [
            it for it in all_items
            if it.get("is_group_owned") and it.get("owner_id") == gid
        ]
        grp_item_counts = Counter(it.get("status", "UNKNOWN") for it in grp_items)

        lines.append(f"### Group: {_md_cell(gname)} (`{gid}`)")
        lines.append("")
        lines.append(f"- **Group Status:** `{gstatus}`")
        lines.append(f"- **Operator Account:** {_md_cell(grp.get('account_username'))} (`{grp.get('account_user_id')}`) | Rank: `{rank}` | Owner: `{is_owner}`")
        lines.append(f"- **Description Cleared:** `{desc_cleared}` | **Shout Cleared:** `{shout_cleared}`")
        if note:
            lines.append(f"- **Notes / Permissions:** {_md_cell(note)}")
        lines.append(f"- **Group Items Tracked:** {len(grp_items)}")
        lines.append("")

        if grp_item_counts:
            lines.append("| Status | Count |")
            lines.append("| --- | ---: |")
            for k in sorted(grp_item_counts):
                lines.append(f"| `{k}` | {grp_item_counts[k]} |")
            lines.append("")

        buckets = _bucket_items(grp_items)
        for bucket_name, bucket_rows in buckets.items():
            lines.extend(_format_bucket_table(bucket_name, bucket_rows))

    content = "\n".join(lines).rstrip() + "\n"
    path.write_text(content, encoding="utf-8")
    return path


def write_support_removal_request(
    state: dict[str, Any],
    output_path: Path | str = "support_removal_request.txt",
) -> Path:
    """Write ready-to-paste Roblox Support ticket text for items requiring support archival."""
    path = Path(output_path)
    items = list(state.get("support_removal_items", {}).values())
    items.sort(key=lambda r: (str(r.get("owner_name", "")), int(r.get("asset_id", 0))))

    lines: list[str] = [
        "========================================================================",
        "ROBLOX SUPPORT TICKET — ASSET ARCHIVAL / REMOVAL REQUEST",
        "========================================================================",
        "",
        "Hello Roblox Support,",
        "",
        "I am the creator/owner (or authorized group owner) of the accounts and",
        "groups listed below. I am proactively cleaning up legacy uploads and",
        "removing any items that could conflict with IP/trademark policies.",
        "",
        "For every asset listed below, I have already:",
        "  1. Taken the item off-sale (if applicable) and disabled distribution/copying.",
        "  2. Scrubbed the item's title to '.' and cleared its description.",
        "",
        "However, self-service archiving/delisting is currently blocked on the",
        "Creator Hub / Marketplace (either due to the 180-day classic clothing",
        "delist waiting period or legacy asset archive restrictions). Please",
        "permanently archive or remove the following Asset IDs from my accounts",
        "and groups:",
        "",
    ]

    if not items:
        lines.append("No items currently require a Roblox Support removal request.")
        lines.append("")
    else:
        lines.append(f"Total Assets Requiring Support Removal: {len(items)}")
        lines.append("-" * 72)
        for idx, item in enumerate(items, start=1):
            asset_id = item.get("asset_id")
            primary_url, creator_url = _asset_urls(item)
            asset_type = item.get("asset_type_name") or "Asset"
            owner_type = item.get("owner_type") or ("Group" if item.get("is_group_owned") else "User")
            owner_name = item.get("owner_name") or "Unknown"
            owner_id = item.get("owner_id") or "-"
            acct_user = item.get("account_username") or "-"
            reason = item.get("reason") or item.get("status") or "Self-archive unavailable"
            unlock_date = item.get("unlock_date_180d")

            lines.append(f"{idx}. Asset ID: {asset_id}")
            lines.append(f"   URL: {primary_url}")
            if primary_url != creator_url:
                lines.append(f"   Creator Hub URL: {creator_url}")
            lines.append(f"   Asset Type: {asset_type}")
            lines.append(f"   Owner: {owner_name} ({owner_type} ID: {owner_id}, Account: {acct_user})")
            lines.append(f"   Reason: {reason}")
            if unlock_date:
                lines.append(f"   180-Day Self-Delist Unlock Date: {unlock_date}")
            lines.append("")

    lines.extend([
        "Thank you for your assistance in archiving/removing these items.",
        "========================================================================",
    ])
    path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return path


def write_manual_visual_review(
    state: dict[str, Any],
    output_path: Path | str = "manual_visual_review.html",
) -> Path:
    """Write standalone dark-UI HTML thumbnail grid for unflagged visual review assets."""
    path = Path(output_path)
    items = list(state.get("visual_review_items", {}).values())
    items.sort(key=lambda r: (str(r.get("owner_name", "")), str(r.get("created") or ""), int(r.get("asset_id", 0))))
    generated_at = html.escape(datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"))

    cards_html: list[str] = []
    for item in items:
        asset_id = int(item.get("asset_id", 0))
        name = html.escape(str(item.get("name") or "(unnamed)"))
        asset_type = html.escape(str(item.get("asset_type_name") or "Asset"))
        created = html.escape(str(item.get("created") or "Unknown"))
        owner_name = html.escape(str(item.get("owner_name") or item.get("account_username") or "Unknown"))
        thumb = item.get("thumbnail_url")
        primary_url, creator_url = _asset_urls(item)

        if thumb:
            thumb_safe = html.escape(str(thumb), quote=True)
            img_block = (
                f'<img src="{thumb_safe}" alt="Asset {asset_id}" loading="lazy" '
                'onerror="this.style.display=\'none\';this.nextElementSibling.style.display=\'flex\';">'
                '<div class="thumb-fallback" style="display:none;">No Preview</div>'
            )
        else:
            img_block = '<div class="thumb-fallback">No Thumbnail Available</div>'

        links_html = f'<a href="{html.escape(primary_url, quote=True)}" target="_blank" rel="noopener noreferrer">Roblox Page</a>'
        if creator_url != primary_url:
            links_html += f'<a href="{html.escape(creator_url, quote=True)}" target="_blank" rel="noopener noreferrer">Creator Hub</a>'
        else:
            links_html += f'<a href="https://www.roblox.com/library/{asset_id}" target="_blank" rel="noopener noreferrer">Library Page</a>'

        cards_html.append(f"""
        <article class="card">
          <div class="thumb-wrap">
            {img_block}
            <span class="badge">{asset_type}</span>
          </div>
          <div class="card-body">
            <h2 class="title" title="{name}">{name}</h2>
            <dl class="meta">
              <div><dt>ID</dt><dd><code>{asset_id}</code></dd></div>
              <div><dt>Owner</dt><dd>{owner_name}</dd></div>
              <div><dt>Created</dt><dd>{created}</dd></div>
            </dl>
            <div class="links">{links_html}</div>
          </div>
        </article>""")

    if cards_html:
        grid_section = f'<section class="grid">{"".join(cards_html)}\n</section>'
    else:
        grid_section = (
            '<div class="empty-state">'
            "<h2>No Items Pending Manual Visual Review</h2>"
            "<p>Zero unflagged image, decal, or classic clothing assets matched the manual visual review bucket.</p>"
            "</div>"
        )

    document = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Manual Visual Review — Unflagged Assets</title>
  <style>
    :root {{
      --bg: #0d1117;
      --surface: #161b22;
      --surface-alt: #1f2630;
      --border: #30363d;
      --text: #e6edf3;
      --muted: #8b949e;
      --accent: #58a6ff;
      --accent-hover: #79c0ff;
      --badge-bg: rgba(13, 17, 23, 0.85);
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.5;
      padding: 2rem 1.5rem 4rem;
    }}
    .container {{
      max-width: 1400px;
      margin: 0 auto;
    }}
    header {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: flex-end;
      gap: 1rem;
      padding-bottom: 1.25rem;
      margin-bottom: 1.75rem;
      border-bottom: 1px solid var(--border);
    }}
    header h1 {{
      margin: 0 0 0.25rem;
      font-size: 1.5rem;
      font-weight: 600;
    }}
    header p {{
      margin: 0;
      color: var(--muted);
      font-size: 0.92rem;
    }}
    .stats {{
      display: flex;
      gap: 0.75rem;
      align-items: center;
      font-size: 0.88rem;
      color: var(--muted);
    }}
    .pill {{
      background: var(--surface);
      border: 1px solid var(--border);
      padding: 0.35rem 0.75rem;
      border-radius: 999px;
      color: var(--text);
      font-weight: 600;
    }}
    .grid {{
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(260px, 1fr));
      gap: 1.25rem;
    }}
    .card {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 10px;
      overflow: hidden;
      display: flex;
      flex-direction: column;
      transition: border-color 0.15s ease, transform 0.15s ease;
    }}
    .card:hover {{
      border-color: var(--accent);
      transform: translateY(-2px);
    }}
    .thumb-wrap {{
      position: relative;
      width: 100%;
      aspect-ratio: 1 / 1;
      background: var(--surface-alt);
      display: flex;
      align-items: center;
      justify-content: center;
      overflow: hidden;
    }}
    .thumb-wrap img {{
      width: 100%;
      height: 100%;
      object-fit: contain;
      display: block;
    }}
    .thumb-fallback {{
      width: 100%;
      height: 100%;
      display: flex;
      align-items: center;
      justify-content: center;
      color: var(--muted);
      font-size: 0.85rem;
      padding: 1rem;
      text-align: center;
    }}
    .badge {{
      position: absolute;
      top: 0.6rem;
      right: 0.6rem;
      background: var(--badge-bg);
      border: 1px solid var(--border);
      color: var(--text);
      font-size: 0.72rem;
      font-weight: 600;
      padding: 0.2rem 0.55rem;
      border-radius: 6px;
    }}
    .card-body {{
      padding: 1rem;
      display: flex;
      flex-direction: column;
      gap: 0.75rem;
      flex: 1;
    }}
    .title {{
      margin: 0;
      font-size: 1rem;
      font-weight: 600;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }}
    .meta {{
      margin: 0;
      display: grid;
      gap: 0.3rem;
      font-size: 0.82rem;
    }}
    .meta div {{
      display: flex;
      justify-content: space-between;
      gap: 0.5rem;
    }}
    .meta dt {{
      color: var(--muted);
    }}
    .meta dd {{
      margin: 0;
      text-align: right;
      word-break: break-all;
    }}
    code {{
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 0.8rem;
      background: var(--surface-alt);
      padding: 0.1rem 0.35rem;
      border-radius: 4px;
    }}
    .links {{
      margin-top: auto;
      display: flex;
      gap: 0.5rem;
      padding-top: 0.4rem;
    }}
    .links a {{
      flex: 1;
      text-align: center;
      text-decoration: none;
      color: var(--accent);
      background: var(--surface-alt);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 0.4rem 0.6rem;
      font-size: 0.82rem;
      font-weight: 500;
    }}
    .links a:hover {{
      color: var(--accent-hover);
      border-color: var(--accent);
    }}
    .empty-state {{
      background: var(--surface);
      border: 1px dashed var(--border);
      border-radius: 12px;
      padding: 3.5rem 1.5rem;
      text-align: center;
      color: var(--muted);
    }}
    .empty-state h2 {{
      margin: 0 0 0.5rem;
      color: var(--text);
      font-size: 1.2rem;
    }}
  </style>
</head>
<body>
  <div class="container">
    <header>
      <div>
        <h1>Manual Visual Review — Unflagged Assets</h1>
        <p>Images, decals, and classic clothing with clean metadata. Inspect thumbnails visually for unlabelled brand/IP imagery.</p>
      </div>
      <div class="stats">
        <span class="pill">{len(items)} Item(s)</span>
        <span>Generated: {generated_at}</span>
      </div>
    </header>
    {grid_section}
  </div>
</body>
</html>
"""
    path.write_text(document, encoding="utf-8")
    return path


def write_all_reports(
    state: dict[str, Any],
    output_dir: Path | str = ".",
) -> dict[str, Path]:
    """Generate cleanup_report.md, support_removal_request.txt, and manual_visual_review.html."""
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    return {
        "cleanup_report": write_cleanup_report(state, out / "cleanup_report.md"),
        "support_removal_request": write_support_removal_request(state, out / "support_removal_request.txt"),
        "manual_visual_review": write_manual_visual_review(state, out / "manual_visual_review.html"),
    }
