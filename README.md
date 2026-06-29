# Job Lead CRM

A 24/7 job lead aggregator with a CRM dashboard. Ingests job leads from Gmail
alerts, JobSpy (Indeed + LinkedIn boards), and Kalibrr; filters against an
eligibility profile; deduplicates; and surfaces every matching lead in a
single web dashboard. You apply manually — the system never posts to any
platform.

Forked from `../Job Application Automation/` (the autonomous-apply variant)
on 2026-05-31. See `.planning/PROJECT.md` for the full motivation and
decisions log.

## Quick start

```bash
# 1. Install deps (Python 3.11+ with uv)
uv sync

# 2. Configure secrets (copy + edit)
cp .env.example .env
# Fill in TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, ANTHROPIC_API_KEY, etc.

# 3. (Once) Set up Gmail OAuth — opens a browser for consent
uv run python scripts/gmail_oauth.py

# 4. Start the API + dashboard
DB_PATH=data/jobs.db uv run uvicorn src.api.app:app --port 8000

# 5. Open the dashboard
open http://localhost:8000/
```

## Day-to-day usage

The dashboard at `http://localhost:8000/` is the daily-use surface. It shows:

- **Pipeline counts** by status (NEW / SAVED / APPLIED / INTERVIEW / OFFER /
  DECLINED / REJECTED_BY_ME / REJECTED)
- **Filter bar** by source (Gmail, JobSpy, Kalibrr) and status
- **Search** by company or title substring
- **Per-row status dropdown** that updates the DB in place via HTMX

Each row's title is a click-through to the original job URL — apply manually
in a new tab, then come back and mark the status.

## Loading data

Three ways leads land in the DB:

### One-shot Gmail history import (6 months back)

```bash
# In one terminal: API running
DB_PATH=data/jobs.db uv run uvicorn src.api.app:app --port 8000

# In another: import LinkedIn alert emails from the last 6 months
uv run python scripts/import_gmail_history.py --months 6
```

Takes ~45 min for ~225 messages. Idempotent — re-running adds zero rows
unless new messages arrived. Costs ~$1-2 in Claude Haiku API tokens.

### One-shot scrape (JobSpy + Kalibrr)

```bash
uv run python scripts/scrape_now.py
```

Runs each of your default search terms against Indeed (via JobSpy) and
Kalibrr, ingesting every result through the eligibility filter. Customise:

```bash
uv run python scripts/scrape_now.py \
  --searches "Business Development" "Growth Marketing" \
  --jobspy-sites indeed --kalibrr-pages 3 \
  --location "Manila, Philippines"
```

### Scheduled (cron via n8n)

Once Phase 3 (VPS deployment) ships, n8n runs Gmail-ingest every 5 minutes
and JobSpy/Kalibrr scrapes every 6-12 hours.

## Architecture

```
Job Boards (JobSpy / Kalibrr / Gmail)
    → src/ingestion/             scrape & normalize jobs
    → src/api/routes/ingest.py   POST /ingest-lead (filter + dedup)
    → src/queue/                 jobs table (SQLite)
    → src/api/routes/crm.py      GET /crm/leads + PATCH /status
    → templates/dashboard.html   HTMX dashboard at /crm/
```

Single SQLite DB at `data/jobs.db`. No browser automation, no AI cover
letter generation, no platform writes — purely read + aggregate.

## Tech stack

- **Python 3.11+** with `uv` for deps
- **FastAPI + Uvicorn** for the API and dashboard
- **Jinja2 + HTMX** for the UI (no SPA framework, no build step)
- **SQLite + aiosqlite + SQLAlchemy 2.0** for storage
- **JobSpy** for Indeed scraping
- **BeautifulSoup4 + httpx** for the Kalibrr custom scraper
- **Gmail API + google-auth** for LinkedIn alert email ingestion
- **Claude Haiku** for parsing LinkedIn alert email bodies into structured leads
- **structlog** for JSON logging
- **n8n** for scheduled orchestration (Phase 3)

## Configuration

| File | Purpose |
|---|---|
| `config/eligibility.yaml` | Job filter rules: title include/exclude, location allow-list, blocklist phrases |
| `config/profile.yaml` | Your professional profile (referenced for context) |
| `.env` | Secrets: ANTHROPIC_API_KEY, TELEGRAM_*, GOOGLE_*, API_KEY |

## Planning artifacts

All planning, decisions, and phase plans live in `.planning/`:

- `.planning/PROJECT.md` — what this is, key decisions, requirements
- `.planning/ROADMAP.md` — 3 phases
- `.planning/STATE.md` — current position
- `.planning/phases/01-ingestion-carry-over/` — Phase 1 (complete)
- `.planning/phases/02-crm-dashboard-and-history/` — Phase 2 (complete)
- `.planning/phases/03-vps-deployment-and-digest/` — Phase 3 (planned)

## Status

- ✅ **Phase 1: Ingestion Carry-Over** — verified, 49/49 tests pass
- ✅ **Phase 2: CRM Dashboard + History Backfill** — live, ~600+ leads imported
- ⏭️ **Phase 3: VPS Deployment + Daily Digest** — planned, not yet executed

## What this is NOT

- Not an autonomous job application bot (that's the abandoned upstream)
- No LinkedIn account writes (zero ban risk)
- No AI cover letter generation (you write them with full context)
- No browser automation (no Camoufox, no Playwright)
- Not multi-user (single-user, no auth)
