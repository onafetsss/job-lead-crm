"""Pydantic request/response schemas for the Job Lead CRM API.

Ingest-only surface: leads come in via /ingest-lead, n8n drives the scrape and
Gmail-poll endpoints, the human applies manually outside the system and updates
lead status via the CRM dashboard.
"""

from pydantic import BaseModel, Field


class LeadIn(BaseModel):
    """Payload for POST /ingest-lead — universal entry point for all lead sources."""

    url: str
    title: str
    company: str
    location: str | None = None
    source: str
    clean_jd: str | None = None
    apply_type: str | None = None
    # When the lead was *originally posted* (NOT ingestion time). For Gmail
    # alerts, this is the email's internalDate; for scrapers it's scrape time.
    # ISO 8601 string from the caller; parsed to datetime in the route.
    posted_at: str | None = None


class LeadOut(BaseModel):
    """Response for POST /ingest-lead."""

    status: str  # "queued" | "rejected" | "duplicate"
    job_id: str | None = None


class ScrapeJobSpyIn(BaseModel):
    """Payload for POST /scrape-jobspy."""

    search_term: str
    location: str = "Remote"
    results_wanted: int = Field(default=25, ge=1, le=100)
    hours_old: int = Field(default=24, ge=1)
    site_names: list[str] = Field(default_factory=lambda: ["indeed"])


class ScrapeKalibrrIn(BaseModel):
    """Payload for POST /scrape-kalibrr."""

    search_term: str
    max_pages: int = Field(default=3, ge=1, le=10)


class PollGmailOut(BaseModel):
    """Response for GET /poll-gmail."""

    message_ids: list[str]
    history_id: str


class FetchEmailBodyIn(BaseModel):
    """Payload for POST /fetch-email-body."""

    message_id: str


class FetchEmailBodyOut(BaseModel):
    """Response for POST /fetch-email-body."""

    body_text: str
    subject: str | None = None
    sender: str | None = None


class ProfileOut(BaseModel):
    """Response for GET /profile."""

    summary: str
    target_roles: list[str]
    key_projects: list[dict]  # type: ignore[type-arg]
    skills: list[str]
    location_preference: str
    availability: str


class LeadView(BaseModel):
    """A single lead as returned by the CRM listing."""

    id: str
    url: str
    title: str
    company: str
    location: str | None
    source: str
    apply_type: str | None
    status: str
    rejection_reason: str | None
    created_at: str  # ISO8601
    posted_at: str | None = None  # ISO8601 — when the job was originally posted (NULL = unknown)
    score: int = 0   # Relevance score, populated for Inbox view; ignored elsewhere


class LeadListOut(BaseModel):
    """Response for GET /crm/leads."""

    leads: list[LeadView]
    total: int
    limit: int
    offset: int


class StatusTransitionIn(BaseModel):
    """Body for PATCH /crm/leads/{id}/status."""

    status: str  # JobStatus value
    note: str | None = None


class CrmStatsOut(BaseModel):
    """Response for GET /crm/stats — counts by status, total, and last activity."""

    by_status: dict[str, int]
    total: int
    last_lead_at: str | None  # ISO8601 of most-recent created_at, or None
