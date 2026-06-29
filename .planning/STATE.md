---
gsd_state_version: 1.0
milestone: v0.1.0
milestone_name: ingest-and-crm-mvp
status: phase_complete
stopped_at: "Phase 2 + Inbox/Pipeline split + analytics + inbox scanner shipped; running full inbox scan to completion"
last_updated: "2026-06-01T11:30:00Z"
last_activity: 2026-06-01
progress:
  total_phases: 3
  completed_phases: 2
  total_plans: 2
  completed_plans: 2
  percent: 66
---

# Project State

## Project Reference

See: .planning/PROJECT.md (created 2026-05-31)

**Core value:** Never miss a relevant job opportunity, and never lose track of
where you applied. Aggregate every matching lead into a single CRM,
deduplicated and pre-filtered against Stefano's eligibility profile.

**Current focus:** Phase 1 — verify the ingestion carry-over works on the new
project structure.

## Current Position

Phase: 2 (CRM Dashboard + History Backfill) — ✅ COMPLETE + 2 EXTENSIONS
Plan: 01-PLAN.md done, 01-SUMMARY.md written. Two follow-ups shipped inline
based on user feedback:
  • Inbox vs Pipeline split with relevance scoring + one-click "Apply"
  • Inbox-driven status detection (scan_inbox_for_applications.py) +
    pipeline analytics widget at top of both views

Pipeline reality (after running scan_inbox_for_applications.py on 12 months
of Gmail):
  • 834 leads in DB
  • 147 ever applied  (98 APPLIED, 10 INTERVIEW, 39 REJECTED_BY_THEM)
  • 110 created from inbox detection (applications outside the alert window)
  • 44 QUEUED (Inbox triage)
  • 245 INBOX_DETECTED audit rows — re-running the scanner is safe (idempotent)

Progress: [██████░░░░] 66%

## Next Phase

Phase 3: VPS Deployment + Daily Digest — deploy the API container to
/opt/stack, schedule n8n scrape workflows on cron, wire the daily Telegram
digest. See .planning/phases/03-vps-deployment-and-digest/01-PLAN.md.

## Accumulated Context

### Decisions

See PROJECT.md Key Decisions table. Most important context for current work:

- This is a fork of `../Job Application Automation/` — same DB schema, same
  ingest code, same eligibility config. The autonomous-apply half has been
  pruned (Camoufox, AI cover letters, LinkedIn Easy Apply, noVNC stack).
- The `apply_type` URL-based fallback from the upstream WIP is included in
  this fork — it's still useful for CRM filtering ("show me LinkedIn jobs
  only") even though the system never applies on Stefano's behalf.

### Pending Todos

None.

### Blockers/Concerns

- The Gmail OAuth token (`.google_token.json`) was copied from the original
  fork. If the original is also running ingest against the same Gmail
  account, both will share `historyId` state and may conflict. Decide which
  one is canonical before deploying Phase 3.
- The original `Job Application Automation/` still has uncommitted WIP from
  the abandoned reCAPTCHA solve-and-resume work. Untouched by this fork; can
  be discarded or stashed at user's discretion.

## Session Continuity

Last session: 2026-06-01T11:48:00Z
Stopped at: Phase 3 deployed. CRM is LIVE at https://leads.runlucid.co with
basic auth (admin + chosen password). APScheduler running 6 cron jobs
24/7 inside the same container — no n8n needed for the CRM. Dropped to
/opt/stack alongside existing n8n + postgres + caddy + (mothballed)
job-app-api on n8n-net network.
- Dashboard live at https://leads.runlucid.co
- Admin/jobs at https://leads.runlucid.co/admin/jobs
- Local dev still at http://localhost:8000/
- 724 leads total: 58 QUEUED + 624 REJECTED (Gmail), 42 REJECTED (Kalibrr)
- 226 LinkedIn alert emails parsed → 1,347 jobs extracted → 682 unique
- 1,623 audit log entries
- 49/49 tests pass
Next action: `/gsd-execute-phase 3` for VPS deploy + daily Telegram digest.
