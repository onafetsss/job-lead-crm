## Project

**Job Lead CRM**

A 24/7 job lead aggregator with a CRM dashboard. Ingests job leads from Gmail
alerts, JobSpy (Indeed + LinkedIn boards), and Kalibrr; filters against
Stefano's eligibility profile; deduplicates; and surfaces every matching lead
in a single web dashboard. Stefano applies to jobs manually — the system never
posts to any platform.

Forked from `../Job Application Automation/` on 2026-05-31 after the autonomous-
apply variant hit fundamental tensions (LinkedIn account ban risk, reCAPTCHA
challenges requiring a human anyway, low-quality AI cover letters, ~90%+ of jobs
unreachable via email-only apply).

**Core Value:** Never miss a relevant job opportunity, and never lose track of
where you applied.

### Constraints

- **Read-only platform integrations** — the system NEVER writes to LinkedIn,
  Indeed, or Kalibrr; only reads via APIs/scrapers
- **Single user** — no auth, no multi-tenancy
- **Self-hosted** — VPS deployment on the existing Hostinger stack alongside n8n
- **Manual apply** — Stefano clicks through to job URLs and applies himself,
  then marks the lead status in the CRM

## Technology Stack

### Core
- **Python 3.11+** — runtime
- **FastAPI** — HTTP surface for ingestion, profile, and CRM dashboard
- **SQLite + aiosqlite + SQLAlchemy 2.0** — single-file DB, async ORM
- **n8n** — orchestrates scheduled scrape + Gmail-poll workflows; calls into
  the FastAPI ingest endpoints over the Docker network
- **JobSpy** — Indeed and LinkedIn board scraping
- **BeautifulSoup4 + httpx** — Kalibrr custom scraper
- **Gmail API + google-auth** — LinkedIn job alert email parsing
- **python-telegram-bot via httpx** — daily digest notifications (no SDK dep)
- **structlog** — JSON logging
- **Pydantic 2** — config + request/response schemas

### Deliberately cut (vs. upstream Job Application Automation)
- Camoufox, Playwright — no browser automation
- Anthropic SDK — no AI cover letters / screening answers
- python-docx, PyMuPDF — no resume parsing (Stefano picks his own resume manually)

### Tooling
- **uv** — dependency management
- **ruff** — lint + format
- **mypy** — type check (strict)
- **pytest + pytest-asyncio** — tests

## Architecture

### Folder Structure

```
Job Lead CRM/
├── main.py                     # CLI entry point (legacy dry-run pipeline)
├── pyproject.toml              # Project config, trimmed deps
├── docker-compose.yml          # API + n8n services
│
├── docker/
│   ├── Dockerfile              # Agent runner image
│   └── Dockerfile.api          # FastAPI service image
│
├── config/
│   ├── eligibility.yaml        # Filter rules (titles, location, blocklist)
│   └── profile.yaml            # Profile metadata (shown in CRM context view)
│
├── data/                       # Runtime SQLite DB (gitignored)
│
├── n8n/workflows/              # Ingest workflows only — no apply workflows
│   ├── gmail-ingest.json
│   ├── jobspy-scrape.json      # + jobspy-{b2b-sales,growth-marketing}.json
│   ├── kalibrr-scrape.json     # + kalibrr-{b2b-sales,growth-marketing,sales}.json
│   ├── error-handler.json
│   └── heartbeat.json
│
├── src/
│   ├── api/
│   │   ├── app.py              # FastAPI factory, lifespan, auth dep
│   │   ├── schemas.py          # Pydantic schemas (ingest + scrape + profile only)
│   │   └── routes/
│   │       ├── ingest.py       # POST /ingest-lead (universal entry)
│   │       ├── gmail.py        # Gmail OAuth + poll
│   │       ├── scrape.py       # POST /scrape-jobspy, /scrape-kalibrr
│   │       └── profile.py      # GET/PUT /profile
│   ├── filter/
│   │   ├── config_loader.py    # eligibility.yaml → Pydantic model
│   │   ├── dedup.py            # URL-hash + content-hash dedup
│   │   └── eligibility.py      # title/location/blocklist filter
│   ├── ingestion/
│   │   ├── gmail_client.py     # Gmail API + LinkedIn-alert parser
│   │   ├── jobspy_runner.py    # JobSpy wrapper
│   │   └── kalibrr_scraper.py  # httpx + BS4 custom scraper
│   ├── preparation/
│   │   └── profile_loader.py   # profile.yaml → Pydantic model
│   ├── queue/
│   │   ├── db.py               # async engine + session factory
│   │   └── models.py           # Job, AuditLogEntry, ... ORM models
│   ├── audit_log.py            # write_audit() + AuditEvent enum
│   └── notify.py               # Telegram send helper (httpx, best-effort)
│
└── tests/
    ├── unit/                   # Isolated unit tests (config, dedup, eligibility)
    └── integration/            # End-to-end tests against real SQLite
```

### Data Flow

```
Job Boards (JobSpy / Kalibrr) + Gmail (LinkedIn alerts)
    → n8n scheduled workflows
    → src/api/routes/ingest.py   (POST /ingest-lead)
    → src/filter/                (dedup + eligibility)
    → src/queue/                 (jobs table: NEW status)
    →
    → [TODO Phase 2] src/api/routes/crm.py (dashboard: list + status transitions)
    → [TODO Phase 3] daily Telegram digest
```

## Conventions

- Async-only — no synchronous I/O in request handlers
- All external calls (Gmail / scrapers / Telegram) wrapped with
  `tenacity` for retry/backoff
- Audit log every state transition; never log PII
- Read-only platform integrations only — never POST to LinkedIn/Indeed/Kalibrr

## GSD Workflow Enforcement

Before using Edit, Write, or other file-changing tools, start work through a
GSD command so planning artifacts and execution context stay in sync.

Use these entry points:
- `/gsd-quick` for small fixes, doc updates, and ad-hoc tasks
- `/gsd-debug` for investigation and bug fixing
- `/gsd-execute-phase` for planned phase work

Do not make direct repo edits outside a GSD workflow unless the user explicitly
asks to bypass it.

## Developer Profile

> Profile not yet configured. Run `/gsd-profile-user` to generate your developer profile.
> This section is managed by `generate-claude-profile` -- do not edit manually.
