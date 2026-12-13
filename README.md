<div align="center">

# Roblox Account & Group Cleaner

**An autonomous, crash-safe Python CLI for auditing and cleaning old Roblox accounts, groups, experiences, classic clothing, and developer assets for copyright/ToS compliance.**

[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Tests: unittest](https://img.shields.io/badge/tests-unittest-2EA44F)](tests/test_scrubber.py)
[![License: MIT](https://img.shields.io/badge/license-MIT-2EA44F)](LICENSE)
[![Safe Default: Dry-Run](https://img.shields.io/badge/default-dry--run-blue)](#quick-start)

</div>

---

## Why This Exists

If you have years-old Roblox accounts or legacy groups full of classic shirts/pants, decals, audio, or forgotten test places, cleaning them manually through Creator Hub takes hours. **Roblox Account & Group Cleaner** crawls every personal and managed group asset with full pagination, flags IP/brand risks or old uploads, protects your active games, scrubs metadata before archiving/taking items off-sale, and gives you ready-to-use reports — including a visual HTML grid for anything left over.

> **Safe by default:** Running `run_scrubber.py` without `--live` performs a **read-only dry-run preview** and writes zero changes to your Roblox accounts.

---

## Key Features

| Capability | Details |
| :--- | :--- |
| **Multi-Account & Group Discovery** | Scans every `.ROBLOSECURITY` token in `cookies.txt` (or `ROBLOX_COOKIES`) plus every owned/managed group (`rank == 255` or asset/game management permissions). |
| **Full Paginated Crawl** | Discovers classic clothing (`Shirt`, `Pants`, `T-Shirt`), avatar items, dev assets (`Decal`, `Image`, `Audio`, `Model`, `Mesh`, `MeshPart`, `Video`, `Animation`), universes, places, badges, and gamepasses. |
| **Configurable Game Protection** | Protect active experiences by Universe ID (`--protect-universe`), name/description keyword (`--protect-keyword`), or creation date (`--protect-created-after`) — automatically protecting linked places, badges, gamepasses, icons, and thumbnails. |
| **Brand / IP Keyword Scanner** | Word-boundary regex scanner covering major fashion, anime, gaming, entertainment, and Roblox-trademark terms, extensible with `--extra-keyword`. |
| **Metadata-First Cleanup Order** | Always wipes `name` to `"."`, `description` to `""`, and disables copying/comments **before** taking items off-sale, delisting, or archiving. |
| **180-Day & Legacy Asset Fallbacks** | Items `< 180` days old or legacy asset types Roblox refuses to self-archive are still wiped & taken off-sale, then queued automatically in `support_removal_request.txt`. |
| **Resilient HTTP & Resume** | Handles `x-csrf-token` `403` refreshes, `429` exponential backoff, `blocksession`/2FA challenge detection without looping, and atomic `cleanup_state.json` checkpoints. |
| **Zero-Leak Cookie Handling** | Extracts tokens strictly in memory, redacts all diagnostic output/state, and optionally zero-byte shreds `cookies.txt` with `--shred-cookies`. |

---

## Quick Start

### 1. Clone & Install

```bash
git clone https://github.com/jjkingty/roblox-account-cleaner.git
cd roblox-account-cleaner
python -m pip install -r requirements.txt
```

### 2. Add Your Cookie(s)

Copy the example file and paste your `.ROBLOSECURITY` token(s) (one per line):

```bash
cp cookies.example.txt cookies.txt
```

> **Security note:** `cookies.txt` is already in `.gitignore`. Never commit or share `.ROBLOSECURITY` tokens. Alternatively, pass tokens via the `ROBLOX_COOKIES` environment variable.

### 3. Preview First (Dry-Run Default)

```bash
python run_scrubber.py --protect-universe 123456789 --older-than-year 2025
```

Inspect `cleanup_report.md` and `manual_visual_review.html` to verify everything that would be touched vs. protected.

### 4. Execute Live Cleanup

```bash
python run_scrubber.py --live --protect-universe 123456789 --older-than-year 2025
```

---

## Common Usage Examples

**Protect active games by keyword or creation date, and clean everything older than 2025:**
```bash
python run_scrubber.py --live \
  --protect-keyword "MyMainGame" "StudioHub" \
  --protect-created-after 2026-01-01 \
  --older-than-year 2025
```

**Personal account sweep only (skip all groups) with extra custom keywords:**
```bash
python run_scrubber.py --live --skip-groups --extra-keyword "Supreme" "Nike" "CustomBrand"
```

**Full group clothing/decal/audio nuke + shred `cookies.txt` after completion:**
```bash
python run_scrubber.py --live --nuke-groups --protect-universe 123456789 --shred-cookies
```

---

## CLI Options

| Flag | Default | Description |
| :--- | :--- | :--- |
| `--cookies PATH` | Auto-detect `cookies.txt` | Path to `.txt` file with `.ROBLOSECURITY` token(s), or uses `ROBLOX_COOKIES` env var. |
| `--live` | `False` (dry-run) | Apply live changes on Roblox. Without this flag, no write requests are sent. |
| `--protect-universe ID [...]` | `[]` | Universe IDs to skip completely (including places, badges, gamepasses, media). |
| `--protect-keyword KW [...]` | `[]` | Case-insensitive keywords in universe name or description to protect. |
| `--protect-created-after DATE` | `None` | Protect universes created on/after `YYYY-MM-DD`. |
| `--older-than-year YYYY` | `None` | Flag personal uploads and non-protected universes created before `YYYY`. |
| `--nuke-groups` | `False` | Flag all group Shirts, Pants, T-Shirts, Decals, Images, and Audio + clear group description/shout. |
| `--clean-all-universes` | `False` | Private and wipe all non-protected universes regardless of age or keywords. |
| `--skip-groups` | `False` | Scan only personal accounts and ignore groups. |
| `--extra-keyword KW [...]` | `[]` | Additional keywords to flag during classification. |
| `--write-delay FLOAT` | `1.5` | Minimum delay (seconds) between mutating API requests. |
| `--state PATH` | `cleanup_state.json` | Atomic checkpoint file for crash-safe `--live` resume. |
| `--output-dir PATH` | `.` | Directory where generated reports are saved. |
| `--shred-cookies` | `False` | Overwrite cookie file with `0x00` bytes and permanently unlink it after `--live` finishes. |

---

## Generated Outputs

After every run (dry-run or live), three local files are written (and ignored by git):

- **`cleanup_report.md`** — Per-account and per-group summary tables (`Archived`, `Off-Saled + Wiped`, `Privated`, `Skipped / Protected`, `Manual Review`, `Failed / Blocked`).
- **`support_removal_request.txt`** — Ready-to-paste list of Asset IDs and direct Roblox URLs for items `< 180` days old or legacy asset types that Roblox blocks from self-archiving.
- **`manual_visual_review.html`** — Standalone dark-mode HTML thumbnail grid for unflagged visual assets (images, decals, clothing) so you can visually spot unlabelled IP in seconds.
- **`cleanup_state.json`** — Created during `--live` runs so interrupted runs resume cleanly without re-processing completed items (stores zero cookie data).

---

## Running Tests

All tests run locally using mocked HTTP sessions and temporary directories (no Roblox account or network required):

```bash
python -m unittest -v tests/test_scrubber.py
```

---

## Security & Privacy

- Cookies are extracted into memory only and **never** printed to stdout/stderr, saved into `cleanup_state.json`, or included in reports.
- Error strings and state payloads pass through `redact_cookies()` as defense-in-depth before persistence.
- `--shred-cookies` overwrites the local cookie file with zero bytes, calls `os.fsync()`, and unlinks it once a `--live` run completes.

## Disclaimer

This tool interacts with Roblox web endpoints using your own authenticated session cookies. Use `--dry-run` first to review classifications before passing `--live`. Always verify your `--protect-universe` / `--protect-keyword` settings before making live changes, as delisting/archiving and metadata wiping are irreversible. Not affiliated with or endorsed by Roblox Corporation.
