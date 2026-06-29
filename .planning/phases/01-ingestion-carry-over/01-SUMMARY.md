# Phase 1 Summary — Ingestion Carry-Over

**Status:** ✅ Complete (2026-05-31)
**Plan:** [01-PLAN.md](./01-PLAN.md) — 4 tasks executed inline

## What was verified

All upstream ingestion code runs cleanly on the new fork's structure:

- `uv sync` installs the trimmed dependency set without errors
- All 49 tests pass (was 4 failing at fork init)
- `main.py --dry-run` against seed leads produces correct decisions:
  2 QUEUED, 3 REJECTED (title/location/exclude paths), 1 DEDUP_SKIP
- Live `main.py` run writes those decisions to SQLite correctly
- `POST /ingest/ingest-lead` against a LinkedIn URL returns `queued` and writes
  the row with `apply_type='linkedin_easy_apply'`
- Re-POSTing the same URL returns `duplicate` (no new row)
- POSTing a non-LinkedIn URL (Indeed) returns `queued` with `apply_type=NULL`
  (conservative classifier behaviour — Indeed/Kalibrr stay unclassified for
  Phase 2 to handle)

## Root cause of the 4 inherited test failures

Test fixtures and `main.py` SAMPLE_LEADS still used "Senior Product Manager" /
"Product Manager" — leftover from when Stefano was targeting PM roles. The
active `config/eligibility.yaml` now targets BD / Growth / AE / Partnerships
titles, so PM fixtures got REJECTED on title_mismatch and broke the tests'
QUEUED assertions.

**Fix:** Replaced PM titles with role-aligned titles (Business Development
Manager / Growth Marketing Manager / Account Executive / Software Engineer /
Junior Business Development) in:

- `main.py` SAMPLE_LEADS
- `tests/integration/test_ingest_endpoint.py`

`tests/integration/test_dry_run_pipeline.py` did NOT need changes — it
constructs its own config inline and only fails on `main.py` SAMPLE_LEADS
ordering through subprocess; updating SAMPLE_LEADS fixed both.

## What changed

- `main.py` — SAMPLE_LEADS titles updated (6 leads → BD / Growth / SWE / AE
  / Junior BD / dup-of-1)
- `tests/integration/test_ingest_endpoint.py` — 4 fixture title strings updated
- No source code changes outside test fixtures + sample data

## Decisions made during execution

- **Conservative apply_type classifier behaviour confirmed correct.** The
  fallback only auto-sets `apply_type='linkedin_easy_apply'` for LinkedIn URLs;
  Indeed/Kalibrr stay NULL. This was intentional carry-over from the
  fork-prep work and is the right Phase 1 behaviour. Phase 2 will introduce
  CRM filtering that handles NULL/Indeed/Kalibrr leads explicitly.
- **Junior Business Development gets REJECTED with `title_mismatch` reason
  string** — actually fires the `exclude: ["Junior"]` rule, but the eligibility
  logic returns a generic `title_mismatch` reason. Filed under "no-op" for
  Phase 1; could refine reason strings in a future hygiene phase if useful.

## Surprises / notes for next phase

- The `Event loop is closed` warning in test runs is benign (an async cleanup
  edge case in pytest fixtures, not a real failure). Leave alone.
- Gmail OAuth token is shared with the original `Job Application Automation/`
  fork — flagged in STATE.md as Phase 3 deploy concern; doesn't block local dev.
- 4 PDF resumes are tracked in git (carried over from original). For CRM mode
  they're not strictly required since Stefano applies manually — could keep
  them as quick-reference or remove before public-repo if that ever happens.

## Files touched in Phase 1

```
main.py
tests/integration/test_ingest_endpoint.py
.planning/STATE.md
.planning/phases/01-ingestion-carry-over/01-PLAN.md (new)
.planning/phases/01-ingestion-carry-over/01-SUMMARY.md (new — this file)
```

## Acceptance against ROADMAP.md success criteria

1. ✅ `uv sync` installs the trimmed dependency set without errors
2. ✅ Existing unit + integration tests pass (49/49 now, was 45/49 + 4 fail)
3. ✅ `main.py` dry-run populates the jobs table with QUEUED + REJECTED rows
   carrying the right `apply_type` values
4. ✅ Real LinkedIn-URL POST to `/ingest-lead` produces a row with
   `apply_type='linkedin_easy_apply'` (Gmail end-to-end deferred — requires a
   real LinkedIn alert email; optional)
5. ✅ Audit log captures every decision (QUEUED / FILTERED_REJECT /
   DEDUP_SKIP visible in the smoke-test logs)

Phase ready to close. Next: Phase 2 (CRM Web Dashboard).
