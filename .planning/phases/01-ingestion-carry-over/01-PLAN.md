# Phase 1 Plan — Ingestion Carry-Over

**Phase:** 01 — Ingestion Carry-Over
**Goal:** All upstream ingestion code runs cleanly in the new project — Gmail
ingest, JobSpy scrape, Kalibrr scrape, eligibility filter, dedup, and audit log
each succeed end-to-end against a fresh SQLite DB on the new project root.

**Mode:** mvp — verification + minor fixture cleanup, no new features

**Plan count:** Single plan (no waves)

---

## Context

This phase verifies the inherited code works on the new fork's structure. The
heavy lifting was already done — the fork was set up cleanly with deps trimmed,
apply-side pruned, fresh planning docs, and 45/49 tests passing on first
`uv sync`. Four tests fail; they were already failing on the upstream too.

Root cause of all 4 failures: test fixtures use **"Senior Product Manager"** as
the job title, but `config/eligibility.yaml` targets BD/Growth/AE roles
("Business Development", "Growth Marketing", "Account Executive", etc.). The
fixture titles miss the include list → eligibility filter rejects them → tests
expecting `queued` status get `rejected`.

This phase fixes that mismatch (test fixtures, not eligibility — Stefano
targets BD/Growth roles), then verifies one real ingest end-to-end.

---

## Tasks

### T-01-01 — Update test fixtures to use a title in the active eligibility include list

**Files:**
- `tests/integration/test_ingest_endpoint.py` (`test_ingest_lead_queued`, `test_ingest_lead_duplicate`)
- `tests/integration/test_cli.py` (`test_dry_run_prints_queued_line`)
- `tests/integration/test_dry_run_pipeline.py` (`test_dry_run_catches_within_batch_duplicate`)

**Change:** Replace `"Senior Product Manager"` with `"Business Development Manager"`
(or any title in `config/eligibility.yaml` `roles.include`). Pick one canonical
test title and use it across all 4 fixtures so future eligibility changes touch
one decision, not four.

**Acceptance:** `uv run pytest` reports 0 failures (was 4).

---

### T-01-02 — Smoke-test JobSpy ingest end-to-end against a real run

**Steps:**
1. Confirm `.env` is populated (DB_PATH, ELIGIBILITY_CONFIG_PATH, etc.)
2. Run `uv run python main.py --dry-run` against the seed leads in `main.py`
3. Confirm the dry-run output shows QUEUED + REJECTED decisions with reasons
4. Inspect `data/jobs.db` with `sqlite3` (or a Python one-liner) to confirm rows
   landed with the expected `status` and `apply_type` values

**Acceptance:**
- Dry-run completes without errors
- DB has both QUEUED + REJECTED rows
- Every QUEUED LinkedIn URL has `apply_type='linkedin_easy_apply'` (validates
  the carried-over `_classify_apply_type_from_url` fallback)
- Every QUEUED non-LinkedIn URL has `apply_type=NULL` (correct — Indeed/Kalibrr
  stay unclassified, will be handled in Phase 2's CRM)

---

### T-01-03 — Smoke-test the FastAPI ingest endpoint

**Steps:**
1. `uv run uvicorn src.api.app:app --port 8000` in one terminal
2. From another terminal, `curl` `POST /ingest/ingest-lead` with a sample
   LinkedIn-URL payload (mock title in include list, mock URL containing
   `linkedin.com/jobs/view/...`)
3. Verify response is `{"status": "queued", "job_id": "..."}`
4. `curl` the same payload again → `{"status": "duplicate", ...}` (dedup works)
5. Verify the row in the DB has `apply_type='linkedin_easy_apply'`

**Acceptance:**
- First POST: queued, row in DB with correct apply_type
- Second POST: duplicate, no new row
- No errors in API logs

---

### T-01-04 — Update STATE.md and commit Phase 1 done

**Steps:**
1. Update `.planning/STATE.md`: status → `phase_complete`, completed phases → 1,
   progress → 33%, stopped_at → "Phase 1 complete — ingest verified end-to-end"
2. Write `.planning/phases/01-ingestion-carry-over/01-SUMMARY.md` capturing what
   was verified and any surprises
3. Atomic commit: `git commit -m "phase 1: ingestion carry-over verified"`

**Acceptance:**
- STATE.md reflects phase 1 complete
- SUMMARY.md exists with verification notes
- Single clean commit on `main`

---

## Out of Scope

- Fixing other pre-existing eligibility/filter logic (defer to Phase 2 if
  surfaced during T-01-02 / T-01-03)
- New CRM dashboard work — that's Phase 2
- VPS deployment — that's Phase 3
- Adding new ingestion sources — none planned for this fork

## Success Criteria (from ROADMAP.md)

1. ✅ `uv sync` installs the trimmed dependency set without errors (done at fork init)
2. After T-01-01: existing unit + integration tests pass (the ingest-only subset that survived the fork)
3. After T-01-02: running JobSpy scrape (via main.py dry-run) populates the
   `jobs` table with QUEUED + REJECTED rows, each with the right `apply_type` value
4. After T-01-03: POSTing a real LinkedIn-URL lead to `/ingest-lead` produces a
   row with `apply_type='linkedin_easy_apply'` (Gmail end-to-end deferred —
   requires real LinkedIn alert email, optional)
5. T-01-02 + T-01-03: audit log captures every decision (QUEUED / FILTERED_REJECT
   / DEDUP_SKIP)

## Estimated effort

~30 min total: T-01-01 is 5 min (find-and-replace one string in 4 files),
T-01-02 is 10 min, T-01-03 is 10 min, T-01-04 is 5 min.
