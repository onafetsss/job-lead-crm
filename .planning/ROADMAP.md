# Roadmap: Job Lead CRM

## Overview

Three phases ship the full CRM aggregator. Phase 1 carries over what already
works from the upstream fork — ingestion, filtering, dedup, audit log — and
verifies it end-to-end on the new project structure. Phase 2 adds the CRM web
dashboard (the new core feature: lead listing, status tracking, filters).
Phase 3 deploys to the existing Hostinger VPS and wires the daily Telegram
digest, much simpler than the upstream Phase 5 (no browser stack, no noVNC,
no reCAPTCHA-solve infrastructure).

## Phases

- [x] **Phase 1: Ingestion Carry-Over** — verified 2026-05-31: 49/49 tests pass, dry-run + API smoke green, LinkedIn URLs correctly classified as `linkedin_easy_apply`
- [x] **Phase 2: CRM Dashboard + History Backfill** — verified 2026-05-31: 13-state lifecycle, validated transitions, dashboard at `/crm/`, JSON + HTMX API, 6-month Gmail backfill importer, manual JobSpy + Kalibrr trigger script
- [ ] **Phase 3: VPS Deployment + Daily Digest** — deploy to the existing Hostinger stack alongside n8n; schedule ingest workflows on cron; daily Telegram digest of new leads since last digest

## Phase Details

### Phase 1: Ingestion Carry-Over
**Goal**: All upstream ingestion code runs cleanly in the new project — Gmail
ingest, JobSpy scrape, Kalibrr scrape, eligibility filter, dedup, and audit log
each succeed end-to-end against a fresh SQLite DB on the new project root.

**Mode**: mvp (mostly verification + minor structural cleanup)

**Depends on**: Nothing (first phase)

**Requirements**: INGEST-01, INGEST-02, INGEST-03, INGEST-04, FILTER-01,
FILTER-02, FILTER-03, OPS-03

**Success Criteria**:
1. `uv sync` installs the trimmed dependency set without errors
2. Existing unit + integration tests pass (the ingest-only subset that
   survived the fork)
3. Running JobSpy scrape against Indeed populates the `jobs` table with
   QUEUED + REJECTED rows, each with the right `apply_type` value
4. Running Gmail ingest against a real LinkedIn alert email produces a row
   with `apply_type='linkedin_easy_apply'`
5. Audit log captures every decision (QUEUED / FILTERED_REJECT / DEDUP_SKIP)

### Phase 2: CRM Web Dashboard
**Goal**: A web page Stefano opens daily to see new leads, click through to
apply manually, and update each lead's status. Replaces the
auto-apply pipeline as the system's primary user-facing surface.

**Mode**: mvp

**Depends on**: Phase 1

**Requirements**: CRM-01, CRM-02, CRM-03

**Success Criteria**:
1. **Status schema:** JobStatus enum extended with CRM lifecycle states
   (`NEW`, `SAVED`, `APPLIED`, `INTERVIEW`, `OFFER`, `DECLINED`, `REJECTED_BY_ME`)
   alongside the existing ingest states (`QUEUED`, `REJECTED`, etc.)
2. **History import:** `scripts/import_gmail_history.py` pulls the last 6
   months of LinkedIn alert emails from Gmail, parses them through the
   existing `gmail_client.py` parser, and POSTs each unique lead to
   `/ingest-lead`. Idempotent — re-running produces zero new rows if no new
   leads arrived
3. **CRM API:** `GET /crm/leads` returns paginated leads with filters
   (source, status, search); `PATCH /crm/leads/{id}/status` transitions a
   lead's status with audit log entry
4. **Dashboard UI:** Visiting `/` shows all leads with title, company, source,
   posted date, click-through URL, and status-transition buttons. Filter bar
   by source/status; search bar by company/title substring
5. **Pipeline data populated:** After history import, the DB has hundreds of
   real LinkedIn leads from the last 6 months, deduplicated and filtered

### Phase 3: VPS Deployment + Daily Digest
**Goal**: The system runs 24/7 on the existing Hostinger VPS, ingesting leads
on schedule, and a daily Telegram digest summarizes new leads accumulated since
the last digest. No browser stack, no noVNC — just FastAPI + SQLite + n8n
calling the existing ingest endpoints.

**Mode**: mvp

**Depends on**: Phase 2

**Requirements**: CRM-04, CRM-05

**Success Criteria**:
1. Container builds from the existing `Dockerfile.api` (no browser image
   required) and deploys into `/opt/stack` alongside n8n
2. Caddy reverse-proxies the CRM dashboard at a subdomain (e.g.,
   `leads.runlucid.co`) with basic auth
3. n8n schedules Gmail/JobSpy/Kalibrr scrape workflows on cron and posts
   new leads to `/ingest-lead`
4. A daily Telegram message arrives summarizing N new leads + a link to the
   dashboard
5. Heartbeat workflow alerts if no ingest event has occurred in N hours
