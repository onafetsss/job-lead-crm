# Project: Job Lead CRM

## What This Is

A 24/7 job lead aggregator with a CRM dashboard. Forked from the Autonomous Job
Application Agent (`../Job Application Automation/`) on 2026-05-31 after the
autonomous-apply path hit fundamental tensions: LinkedIn account ban risk,
reCAPTCHA challenges that require a human anyway, low-quality AI cover letters,
and 90%+ of jobs unreachable via email-only apply.

This fork keeps the high-value half of the original — ingestion, filtering,
deduplication, audit logging — and replaces the auto-apply half with a CRM
dashboard. Stefano applies to jobs manually with full context; the system
guarantees he never misses an eligible opportunity and tracks the status of
every application without the cognitive load of doing it in his head.

## Core Value

**Never miss a relevant job opportunity, and never lose track of where you
applied.** Surface every matching lead from Gmail alerts, Indeed, LinkedIn (via
JobSpy), and Kalibrr into a single CRM, deduplicated and pre-filtered against
Stefano's eligibility profile. Track lead status (New / Saved / Applied /
Interview / Offer / Declined) from one dashboard.

## Requirements

### Validated (inherited from upstream)
- **INGEST-01**: Gmail API watches LinkedIn job alert digests and parses leads
- **INGEST-02**: JobSpy scrapes Indeed (+ optionally LinkedIn boards) for new leads
- **INGEST-03**: Kalibrr custom scraper covers Manila-region jobs
- **INGEST-04**: Universal `/ingest-lead` endpoint deduplicates and filters
- **FILTER-01**: Title keyword match against `eligibility.yaml`
- **FILTER-02**: Location and blocklist filters
- **FILTER-03**: Cross-source deduplication (URL hash + company/title/location)
- **OPS-03**: Structured audit log (every decision recorded)

### Active (CRM-specific, to be planned)
- **CRM-01**: Web dashboard listing all NEW leads with title, company, source, age, URL
- **CRM-02**: Manual status transitions (New → Saved/Applied/Skipped, Applied → Interview/Rejected/Offer)
- **CRM-03**: Filter and search across leads (by source, title, company, status, date)
- **CRM-04**: Daily Telegram digest of new leads accumulated since last digest
- **CRM-05**: VPS deployment for 24/7 ingestion (much simpler than upstream — no browser stack)

### Out of Scope (deliberately cut from upstream)
- Autonomous form submission (LinkedIn Easy Apply, email apply, Kalibrr native apply)
- AI-generated cover letters / screening answers
- Resume selection and management
- Camoufox / Playwright browser automation
- noVNC remote-solve infrastructure
- LinkedIn account anti-detection (no LinkedIn account writes ever happen)

## Key Decisions

| Date | Decision | Rationale |
|---|---|---|
| 2026-05-31 | Fork Job Application Automation as ingestion-only CRM | Auto-apply path required human-in-loop for reCAPTCHA anyway, plus carried account-ban risk and low-quality cover letters. CRM variant delivers the highest-value half of the original at a fraction of the complexity and zero risk. |
| 2026-05-31 | Drop Camoufox, Playwright, Anthropic SDK from dependencies | No browser automation, no LLM in the loop. Stefano writes his own cover letters. Eliminates ~70% of the dependency surface and all account-ban risk. |
| 2026-05-31 | Keep apply_type classifier (URL-based fallback in `/ingest-lead`) | Useful for CRM filtering ("show me LinkedIn jobs only") even though the system never applies to them. |
| 2026-05-31 | Inherit eligibility.yaml + profile.yaml as-is | Same person, same job targets, same filter logic — no change needed. |
| 2026-05-31 | Inherit Gmail/JobSpy/Kalibrr ingestion code as-is | The ingest half of the upstream is the proven half. |

## Constraints

- **Single user** — no auth, no multi-tenancy
- **Self-hosted** — VPS deployment (sharing the existing Hostinger stack with n8n)
- **SQLite** — single-file DB, no Postgres
- **Manual apply** — Stefano clicks through to job URLs and applies himself
- **No platform writes** — the system NEVER posts to LinkedIn / Indeed / Kalibrr;
  only reads
