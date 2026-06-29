# Phase 2 Plan — CRM Dashboard + History Backfill

**Phase:** 02 — CRM Dashboard + History Backfill
**Goal:** A working CRM with 6 months of historical applications, real-time
pipeline data from email + JobSpy + Kalibrr, and per-lead status tracking via
a web UI.

**Mode:** mvp — vertical slice, minimal UI, function over polish

---

## Strategy

Six tasks, ordered to deliver value early and de-risk the unknowns:

- **T-02-01** unlocks status semantics (cheap; everything depends on it)
- **T-02-02** populates the DB with real data (biggest novelty; do it next
  so the rest is built against realistic data)
- **T-02-03 + T-02-04** put a UI on top
- **T-02-05 + T-02-06** verify + ship

---

## Tasks

### T-02-01 — Extend JobStatus with CRM lifecycle states

**Why:** The current enum only has ingest states (`DISCOVERED`/`QUEUED`/`REJECTED`
+ leftover apply states). The CRM needs lifecycle states for manual application
tracking (`SAVED`, `APPLIED`, `INTERVIEW`, `OFFER`, `DECLINED`,
`REJECTED_BY_ME`).

**Files:**
- `src/queue/models.py` — add new enum members, keep existing ones for backward
  compat
- `src/audit_log.py` — add `AuditEvent.STATUS_TRANSITION` for CRM-side moves

**Acceptance:**
- `JobStatus.SAVED`, `APPLIED`, `INTERVIEW`, `OFFER`, `DECLINED`,
  `REJECTED_BY_ME` all resolvable by value
- `AuditEvent.STATUS_TRANSITION` resolvable
- All existing tests still pass

---

### T-02-02 — Gmail history import script (last 6 months)

**Why:** This is the value-creation step. After this runs, the DB has real
pipeline data and the CRM is actually useful.

**Files:**
- `scripts/import_gmail_history.py` (new) — pulls LinkedIn alert emails from
  Gmail using `q='from:jobalerts-noreply@linkedin.com after:YYYY/MM/DD'`,
  parses each through the existing `src.ingestion.gmail_client._extract_plain_text`
  + parser pipeline, POSTs each lead to `/ingest/ingest-lead` running locally
- Idempotent: dedup at `/ingest-lead` (URL hash) handles re-runs
- Logs progress: "fetched 247 messages, ingested 89 leads, deduped 158"

**Acceptance:**
- Script runs without errors
- DB grows by some number of LinkedIn-URL leads with
  `apply_type='linkedin_easy_apply'` and `source='gmail'`
- Re-running the script the same day adds 0 new rows
- At least one historical lead is in QUEUED state (not REJECTED) so the CRM
  has data to display

---

### T-02-03 — CRM API endpoints

**Why:** Decouple the UI from the data layer. A future iOS/mobile UI or a
different web framework can hit the same endpoints.

**Files:**
- `src/api/routes/crm.py` (new):
  - `GET /crm/leads` — paginated list with filters: `?source=...&status=...&search=...&limit=50&offset=0`. Returns JSON `{leads: [...], total: N}`
  - `PATCH /crm/leads/{id}/status` — body `{"status": "APPLIED", "note": "..."}`. Validates target status is a legal CRM transition, updates `jobs.status`, writes `AuditEvent.STATUS_TRANSITION` row
  - `GET /crm/stats` — counts by status for the dashboard summary
- `src/api/app.py` — register the new router under `/crm`
- `src/api/schemas.py` — `LeadView`, `StatusTransitionIn`, `CrmStatsOut`

**Acceptance:**
- `curl GET /crm/leads` returns leads as JSON
- `curl PATCH /crm/leads/{id}/status -d '{"status":"APPLIED"}'` mutates DB
  and writes audit entry
- Invalid status transitions return 400 (e.g., can't go QUEUED → OFFER directly)

---

### T-02-04 — Minimal CRM web UI

**Why:** Status marking requires a UI. Keep it MVP — no SPA framework, just
server-rendered HTML with HTMX for the status transitions.

**Files:**
- `src/api/routes/crm.py` — add `GET /` (serves the dashboard HTML)
- `templates/dashboard.html` (new) — Jinja2 template; lists leads in a table
  with filter controls and a status dropdown per row
- `templates/_lead_row.html` (new) — HTMX partial that re-renders after a
  status transition
- `pyproject.toml` — add `jinja2` and `python-multipart` (HTMX form posts)

**UI minimum:**
- Header: counts by status (NEW / SAVED / APPLIED / INTERVIEW / OFFER /
  REJECTED_BY_ME)
- Filter bar: source dropdown (All/Gmail/Indeed/Kalibrr/LinkedIn), status
  dropdown, search box (company or title substring)
- Table: title (clickable → opens job URL in new tab), company, source,
  posted date, status dropdown (updates via HTMX `hx-patch`)
- No login, no styling beyond a single CSS reset + table styles

**Acceptance:**
- `curl GET /` returns HTML containing at least one lead row
- Clicking the status dropdown for a lead updates the DB and re-renders the
  row in place (via HTMX)
- Filtering by status hides non-matching rows on the server

---

### T-02-05 — Run history import + verify pipeline data

**Steps:**
1. Make sure `.google_token.json` is valid (renew if needed via
   `uv run python scripts/gmail_oauth.py`)
2. Start the API: `uv run uvicorn src.api.app:app --port 8000` in one terminal
3. Run import: `uv run python scripts/import_gmail_history.py --months 6`
4. Open `http://localhost:8000/` in a browser
5. Verify: leads visible, status dropdowns work, filters work

**Acceptance:**
- After import, `SELECT COUNT(*) FROM jobs WHERE source='gmail'` is > 0
- Dashboard renders with the imported leads
- Marking one lead as APPLIED transitions the status and shows in audit log

---

### T-02-06 — Phase 2 SUMMARY + commit

**Steps:**
1. Update `STATE.md` to `phase_complete`, progress 66%
2. Mark Phase 2 done in ROADMAP.md
3. Write `02-SUMMARY.md` capturing what shipped, surprises, data volume
4. Single atomic commit per task (T-02-01 through T-02-04) — already done
   incrementally; this task just adds STATE/SUMMARY/ROADMAP

**Acceptance:**
- Clean commit history: T-02-01, T-02-02, T-02-03, T-02-04, T-02-05+06
- All tests pass

---

## Out of Scope (deferred to Phase 3)

- VPS deployment
- Daily Telegram digest
- n8n cron scheduling of ingest workflows
- Auth (single-user local + future basic-auth via Caddy)

## Estimated Effort

~4-6 hours total: T-02-01 (15 min), T-02-02 (90 min), T-02-03 (60 min),
T-02-04 (90 min), T-02-05 (30 min), T-02-06 (15 min).
