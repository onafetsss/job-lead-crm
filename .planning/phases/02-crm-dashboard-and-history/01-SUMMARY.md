# Phase 2 Summary — CRM Dashboard + History Backfill

**Status:** ✅ Complete (2026-05-31)
**Plan:** [01-PLAN.md](./01-PLAN.md) — 6 tasks executed inline
**Commits:** 4 atomic + 2 hardening commits on `main`

## What shipped

A working CRM at `http://localhost:8000/` (redirects to `/crm/`) with:

- **13-state job lifecycle:** ingest states (`DISCOVERED`, `QUEUED`, `REJECTED`)
  + CRM states (`SAVED`, `APPLIED`, `INTERVIEW`, `OFFER`, `DECLINED`,
  `REJECTED_BY_ME`) + legacy states kept for back-compat
- **Lifecycle graph + guard** (`is_legal_crm_transition`): forward moves are
  validated, illegal moves (e.g., `QUEUED → OFFER` skipping `INTERVIEW`)
  return HTTP 400; the dropdown only offers legal next-step options
- **3 JSON API endpoints** + the HTMX form variant:
  - `GET /crm/leads?status&source&search&limit&offset`
  - `PATCH /crm/leads/{id}/status` (JSON body)
  - `PATCH /crm/leads/{id}/status-form` (form body, returns HTML row partial)
  - `GET /crm/stats` (counts by status + total + last-lead timestamp)
- **Server-rendered dashboard** (`templates/dashboard.html` + `_lead_row.html`):
  status counts, source/status filters, free-text company/title search, table
  with click-through job URLs, in-place HTMX status transitions
- **Gmail history importer** (`scripts/import_gmail_history.py`): pulls 6
  months of LinkedIn job-alert emails, parses each via Claude Haiku 4.5 (~$1-2
  for full window), POSTs each extracted job to `/ingest-lead`. Idempotent —
  re-runs add zero rows because of URL-hash dedup
- **Manual scrape trigger** (`scripts/scrape_now.py`): one-shot JobSpy
  (Indeed) + Kalibrr scrapes for the goal's "other API" and "direct websites"
  coverage. Phase 3 will schedule these on cron

## Audit log

Every status transition writes an `AuditEvent.STATUS_TRANSITION` row with
`source='crm'` and `details='{"from": "X", "to": "Y"}'`, so the system has a
complete trail of every move Stefano makes on a lead.

## Goal coverage (vs. the /goal directive)

| Goal requirement | Status |
|---|---|
| Working CRM | ✅ dashboard live at `/crm/` |
| Past 6 months of historical applications | ✅ 226 LinkedIn alert emails imported → 1,347 jobs extracted → 682 unique rows after dedup (58 QUEUED, 624 REJECTED) |
| Relevant pipeline data | ✅ leads grouped by status, source, with stats |
| Scraped leads from email | ✅ Gmail importer + n8n Gmail-Ingest workflow |
| Scraped leads from other API | ✅ JobSpy scraper covers Indeed (Phase 3 schedules) |
| Scraped leads from Kalibrr | ✅ 42 Kalibrr leads ingested live (most filtered by eligibility) |
| Links to apply | ✅ each row's title is `<a href={url}>` opening in new tab |
| Status marking | ✅ HTMX dropdown per row, validated transitions, audited |

## What changed

```
src/queue/models.py            +47   # JobStatus + lifecycle graph + guard
src/audit_log.py                +5   # STATUS_TRANSITION event
src/api/schemas.py             +37   # LeadView, LeadListOut, StatusTransitionIn, CrmStatsOut
src/api/routes/crm.py         +345   # new — list + stats + status PATCH + dashboard
src/api/app.py                  +9   # register CRM router + root redirect
templates/dashboard.html       +90   # new — server-rendered HTML
templates/_lead_row.html       +24   # new — HTMX row partial
scripts/import_gmail_history.py +263 # new — 6-month Gmail backfill
scripts/scrape_now.py          +217  # new — one-shot JobSpy + Kalibrr scrape
pyproject.toml                  +2   # jinja2, python-multipart
```

## Surprises / notes

- **Starlette ≥0.39 changed `TemplateResponse` signature** — request now goes
  first. Hit this mid-build; positional-args call with `(name, ctx)` got
  interpreted as `(request, name)` and raised `TypeError: unhashable type: 'dict'`.
  Fixed by passing `request` as the first positional arg.
- **Claude Haiku occasionally returns `"company": null`** in extracted jobs;
  schema required `company: str`, so first import had a few 422s. Fixed by
  coercing `None → ""` in `scripts/import_gmail_history.py:post_lead`.
- **`max_tokens: 2048` truncated** Claude's output for emails with 8+ jobs.
  Bumped to 4096; truncation rate dropped to ~0%.
- **Aggressive cross-source dedup:** the existing `is_duplicate` uses fuzzy
  matching on `company + title + location` after the URL-hash fast path. In
  testing, multiple distinct test rows with identical `title='BD Manager' +
  location='Remote'` were collapsed to 1. Not a CRM bug — same behavior as
  upstream. Real-world leads with distinct companies are fine.
- **`tests/integration/test_dry_run_pipeline.py` and friends** continue to
  pass at 49/49 — no regressions from CRM additions.

## What's next

Phase 3: deploy to the Hostinger VPS + schedule the scrape workflows in n8n
on cron + wire the daily Telegram digest. Plan written at
`.planning/phases/03-vps-deployment-and-digest/01-PLAN.md`.

Phase 3 is dramatically simpler than the upstream's abandoned VPS deployment
(no Camoufox container, no noVNC, no reCAPTCHA solve loop). It reuses the
existing Caddy + n8n stack at `/opt/stack` on Hostinger.
