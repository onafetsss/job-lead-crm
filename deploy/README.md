# VPS Deploy Runbook — Job Lead CRM

Deploys the Job Lead CRM (FastAPI + APScheduler + SQLite) onto the existing
Hostinger `/opt/stack` compose project alongside the already-running n8n +
Caddy + postgres. **No browser stack, no noVNC** — much simpler than the
upstream Job Application Automation deploy.

**Target:** `root@srv1505084` (Hostinger, Ubuntu 24.04).
**Public URL:** `https://leads.runlucid.co` (set up in step 6).
**Legend:** **[MAC]** run on your laptop · **[VPS]** run on the server · **[DNS]** at your DNS provider.

---

## Prerequisites

- Existing `/opt/stack` compose project on the VPS (already running: postgres, n8n, caddy)
- Docker network `n8n-net` already exists (created by `/opt/stack/docker-compose.yml`)
- Hostinger Browser terminal access OR SSH to `root@srv1505084` (Mac: `ssh root@srv1505084`)
- Your local `.env` has `ANTHROPIC_API_KEY` set
- A GitHub repo for this fork (you'll create it in step 1 if needed)

---

## 1. Push the code to GitHub  **[MAC]**

```bash
cd "/path/to/job-lead-crm"

# Sanity-check that no secrets are tracked
git ls-files | grep -E '\.google_(token|credentials)|\.env$' \
  && echo "ABORT: secret tracked" \
  || echo "ok, no secrets tracked"

# Create the GitHub repo if it doesn't exist yet (uses gh CLI; or do it in the web UI)
gh repo create onafetsss/job-lead-crm --private --source . --remote origin --push

# If gh isn't installed: create the repo on github.com manually, then:
#   git remote add origin git@github.com:onafetsss/job-lead-crm.git
#   git push -u origin main
```

---

## 2. Clone on the VPS  **[VPS]**

If the VPS already has an SSH key with access to your GitHub account (the
upstream project used one — see auto-memory), skip ahead to the `git clone`.
Otherwise generate a deploy key dedicated to this repo:

```bash
ssh-keygen -t ed25519 -f /root/.ssh/job_lead_crm_deploy -N "" -C "job-lead-crm-vps"
cat /root/.ssh/job_lead_crm_deploy.pub
# → Copy the output, then on github.com:
#   Settings → Deploy keys (on the repo) → Add deploy key → paste → save (read-only is fine)

cat >> /root/.ssh/config <<'EOF'

Host github.com-job-lead-crm
    HostName github.com
    IdentityFile /root/.ssh/job_lead_crm_deploy
    IdentitiesOnly yes
EOF

git clone git@github.com-job-lead-crm:onafetsss/job-lead-crm.git /opt/job-lead-crm
```

If you reused an existing key, plain `git clone git@github.com:onafetsss/job-lead-crm.git /opt/job-lead-crm` works.

---

## 3. Transfer secrets to the VPS  **[MAC → VPS]**

The Gmail OAuth token + the `.env` file are gitignored — copy them up manually:

```bash
# [MAC] sftp / scp into a dedicated host dir
ssh root@srv1505084 'mkdir -p /opt/job-lead-crm-data'

scp ".google_token.json"          root@srv1505084:/opt/job-lead-crm-data/.google_token.json
scp ".google_credentials.json"    root@srv1505084:/opt/job-lead-crm-data/.google_credentials.json

# OPTIONAL but recommended: copy your local data/jobs.db up so the VPS starts
# with all your existing pipeline (834 leads, 147 applications). Otherwise the
# scheduler builds it fresh from Gmail history over the first ~30 minutes.
scp "data/jobs.db"                root@srv1505084:/opt/job-lead-crm-data/jobs.db
```

Permissions:

```bash
# [VPS]
chmod 600 /opt/job-lead-crm-data/.google_token.json
chmod 600 /opt/job-lead-crm-data/.google_credentials.json
chmod 600 /opt/job-lead-crm-data/jobs.db   # if you copied it
```

---

## 4. Wire up secrets in /opt/stack/.env  **[VPS]**

The compose snippet (next step) reads `${JOB_LEAD_CRM_API_KEY}`,
`${ANTHROPIC_API_KEY}`, `${TELEGRAM_BOT_TOKEN}`, `${TELEGRAM_CHAT_ID}` from the
existing stack env file:

```bash
# [VPS] Append to /opt/stack/.env (create if it doesn't exist)
cat >> /opt/stack/.env <<EOF

# --- Job Lead CRM ---
JOB_LEAD_CRM_API_KEY=$(openssl rand -hex 32)
ANTHROPIC_API_KEY=sk-ant-REPLACE-ME
TELEGRAM_BOT_TOKEN=
TELEGRAM_CHAT_ID=
EOF

chmod 600 /opt/stack/.env
# Then edit it to paste your real ANTHROPIC_API_KEY (same one you have locally).
nano /opt/stack/.env
```

The Telegram values stay blank for now — we'll set them up in the next phase.

---

## 5. Add the service to /opt/stack/docker-compose.yml  **[VPS]**

Merge the service block from `deploy/docker-compose.crm.snippet.yml` into the
existing `services:` section of `/opt/stack/docker-compose.yml`:

```bash
# [VPS] Open the snippet and copy its contents
cat /opt/job-lead-crm/deploy/docker-compose.crm.snippet.yml

# Open /opt/stack/docker-compose.yml in nano, paste the `job-lead-crm-api:`
# block under `services:`. The `networks:` block at the bottom already
# declares n8n-net — leave it alone.
nano /opt/stack/docker-compose.yml
```

Build + start:

```bash
cd /opt/stack
docker compose up -d --build job-lead-crm-api

# Confirm it's running
docker ps --filter "name=job-lead-crm" --format "table {{.Names}}\t{{.Status}}"

# Watch the startup logs — you should see APScheduler register all 6 jobs
docker logs --tail 40 stack-job-lead-crm-api-1
```

---

## 6. DNS + Caddy: expose leads.runlucid.co  **[DNS + VPS]**

**[DNS]** Add an A record at your domain registrar:

| Type | Name      | Value                          | TTL |
|------|-----------|--------------------------------|-----|
| A    | `leads`   | VPS public IP (`curl -s ifconfig.me` on the VPS to find it) | 300 |

**[VPS]** Generate a basic-auth password hash:

```bash
docker exec -it stack-caddy-1 caddy hash-password
# Enter a password (you'll type it twice)
# Copy the $2a$14$... bcrypt hash that's printed.
```

Edit `/opt/stack/Caddyfile`:

```bash
nano /opt/stack/Caddyfile
# Paste the block from /opt/job-lead-crm/deploy/Caddyfile.crm.snippet
# Replace JLC_BASIC_AUTH_HASH with the bcrypt hash from above.
```

Reload Caddy:

```bash
docker exec stack-caddy-1 caddy reload --config /etc/caddy/Caddyfile
```

---

## 7. Smoke test  **[MAC]**

```bash
# Should return 401 (basic auth challenge)
curl -sI https://leads.runlucid.co | head -1

# Should return 302 → /crm/inbox with the right credentials
curl -sI --user admin:<your-password> https://leads.runlucid.co | head -3

# Open it
open https://leads.runlucid.co
```

You should see your dashboard with the full pipeline (or an empty DB if you
skipped the `jobs.db` copy in step 3 — Gmail history import will fill it
within ~30 minutes via the scheduler).

---

## 8. Verify the scheduler is running  **[BROWSER]**

Visit `https://leads.runlucid.co/admin/jobs`. Within ~5 minutes of startup,
the first Gmail polls should fire. Subsequent runs land in the "Recent runs"
table with status pills (success/error). If anything is in `error` state, the
`output_tail` column shows the last ~600 chars of stderr so you can diagnose.

---

## 9. Day-to-day operations

### Push a code change

```bash
# [MAC]
git push origin main

# [VPS]
cd /opt/job-lead-crm && git pull
cd /opt/stack && docker compose up -d --build job-lead-crm-api
```

### Backup the DB nightly

```bash
# [VPS] One-time cron setup
mkdir -p /opt/backups
( crontab -l 2>/dev/null
  echo "0 3 * * * sqlite3 /opt/job-lead-crm-data/jobs.db \".backup /opt/backups/jobs-\$(date +\\%F).db\""
) | crontab -
```

### Tail logs

```bash
docker logs -f --tail 100 stack-job-lead-crm-api-1
```

---

## Roll-back

If something breaks, the data volume (`/opt/job-lead-crm-data`) is independent
of the container — data survives any rebuild:

```bash
cd /opt/job-lead-crm
git log --oneline -5            # find the previous good commit
git checkout <previous-commit>
cd /opt/stack && docker compose up -d --build job-lead-crm-api
```

n8n, postgres, and Caddy are not modified by this runbook beyond appending
new blocks, so a CRM rollback never affects them.
