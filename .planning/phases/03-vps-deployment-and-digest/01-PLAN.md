# Phase 3 Plan — VPS Deployment + Daily Digest

**Phase:** 03 — VPS Deployment + Daily Digest
**Goal:** The CRM runs 24/7 on the existing Hostinger VPS alongside n8n, ingest
runs on cron, and Stefano gets a daily Telegram digest of new leads with a link
to the dashboard.

**Mode:** mvp — reuse the existing /opt/stack Caddy+n8n setup, no browser stack,
no noVNC. This phase is dramatically simpler than the upstream's abandoned
Phase 05 because there's no Camoufox container, no reCAPTCHA solving, no
display stack.

---

## Tasks

### T-03-01 — Deploy the API container to /opt/stack

**Files:**
- `deploy/Caddyfile.crm.snippet` (new) — Caddy reverse-proxy block for the CRM
  subdomain (e.g., `leads.runlucid.co`), basic-auth protected
- `deploy/stack.crm.snippet.yml` (new) — `job-lead-crm-api` service block to
  add to `/opt/stack/docker-compose.yml`, sharing `data/` volume + network
- `deploy/README.md` (overwrite the inherited LinkedIn-flavored runbook) —
  walks Stefano through DNS, deploy keys, first-build steps

**Steps:**
1. From Mac, push current main to GitHub repo (if not done already)
2. SSH to VPS, `git clone` into `/opt/job-lead-crm`
3. Add the service block to `/opt/stack/docker-compose.yml`
4. Add the Caddy snippet to `/opt/stack/Caddyfile`
5. `docker compose up -d --build job-lead-crm-api caddy`
6. `curl -sI https://leads.runlucid.co` → 401 (basic auth) or 200 with creds

**Acceptance:** Dashboard accessible at the public subdomain, behind basic auth.

---

### T-03-02 — Wire n8n scheduled scrapes

**Files:**
- `n8n/workflows/gmail-ingest.json` (already exists) — verify the
  `http://job-app-api:8000` URLs are updated to `http://job-lead-crm-api:8000`
- Same for `jobspy-scrape.json`, `kalibrr-scrape.json`, `*-b2b-sales.json`,
  `*-growth-marketing.json`, `error-handler.json`, `heartbeat.json`

**Steps:**
1. Bulk find-and-replace `job-app-api` → `job-lead-crm-api` in all
   n8n/workflows/*.json
2. Import each workflow into the running n8n instance via the n8n UI (or via
   the n8n CLI / import API)
3. Activate Gmail Ingest (every 5 min), JobSpy Scrape variants (every 6 hours),
   Kalibrr Scrape variants (every 12 hours), Heartbeat (every 30 min)
4. Watch one full cycle to confirm leads land in the DB

**Acceptance:** Active scrape workflows show successful runs in n8n's UI;
new rows appear in the `jobs` table over the course of a day.

---

### T-03-03 — Daily Telegram digest

**Files:**
- `scripts/send_daily_digest.py` (new) — query the DB for leads created since
  the last digest timestamp; format as a Telegram message with counts by status
  + top 5 highlights + dashboard link; send via `src.notify.send_telegram`
- `n8n/workflows/daily-digest.json` (new) — cron trigger at e.g. 8am Manila;
  POSTs to `/crm/send-digest` (new endpoint that invokes the script)
- `src/api/routes/crm.py` — add `POST /crm/send-digest` that runs the digest
  logic (so n8n only needs to ping, not run Python)
- `src/queue/models.py` — store `last_digest_at` in `AgentConfig` table

**Acceptance:** A Telegram message arrives every morning summarising new
leads + a link to `leads.runlucid.co`.

---

### T-03-04 — Heartbeat alert

**Files:** `n8n/workflows/heartbeat.json` (verify), `src/api/routes/`-level
"last ingest timestamp" endpoint may already exist; if not, add one.

**Steps:** Configure n8n to check `last_lead_at` from `/crm/stats` every 30 min
and alert via Telegram if no new lead in N hours.

**Acceptance:** Killing the API container triggers a Telegram alert within
30 min.

---

### T-03-05 — Backup + verify + close phase

**Steps:**
1. Add a daily `data/jobs.db` snapshot (rsync to a local Mac dir, or to a
   Hostinger snapshot volume)
2. Run for 24 hours; confirm DB grew + dashboard is responsive
3. Update STATE.md, ROADMAP.md, write 03-SUMMARY.md, atomic commit

**Acceptance:** Phase closes with the system genuinely running 24/7.

---

## Out of Scope

- Multi-user / auth beyond basic-auth (single-user CRM)
- Mobile-optimised UI (defer until pain emerges)
- Notification preferences UI (digest cadence is hard-coded; change in cron)
- Re-introducing auto-apply (deliberately killed in the fork — see PROJECT.md)

## Estimated Effort

~4-6 hours: T-03-01 deploy (2 hr including DNS), T-03-02 n8n wiring (60 min),
T-03-03 digest (90 min), T-03-04 heartbeat (30 min), T-03-05 verify (30 min).
