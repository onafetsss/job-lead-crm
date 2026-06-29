import uuid
from datetime import datetime
from enum import Enum

from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import DeclarativeBase, relationship


class Base(DeclarativeBase):
    pass


class JobStatus(str, Enum):
    # --- Ingest pipeline states (set by /ingest-lead + filter) ---
    DISCOVERED = "DISCOVERED"          # raw lead seen, not yet decided (rarely persisted)
    QUEUED = "QUEUED"                  # passed eligibility, in NEW bucket for the CRM
    REJECTED = "REJECTED"              # filtered out by eligibility rules
    # --- CRM lifecycle states (set by user via dashboard or inferred from inbox) ---
    SAVED = "SAVED"                          # user bookmarked for later
    APPLIED = "APPLIED"                      # application submitted; tracking outcome
    INTERVIEW = "INTERVIEW"                  # interview scheduled or in progress
    OFFER = "OFFER"                          # offer received
    DECLINED = "DECLINED"                    # user declined the offer / opportunity
    REJECTED_BY_ME = "REJECTED_BY_ME"        # user dismissed lead without applying
    REJECTED_BY_THEM = "REJECTED_BY_THEM"    # employer rejected the application (inferred from inbox)
    # --- Legacy ingest states (kept for backward-compat with historical rows) ---
    APPLYING = "APPLYING"
    SUBMITTED = "SUBMITTED"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"
    NEEDS_HUMAN = "NEEDS_HUMAN"


# Legal forward transitions for CRM status moves (validated by /crm/leads/{id}/status).
CRM_FORWARD_TRANSITIONS: dict["JobStatus", set["JobStatus"]] = {}


def _build_transitions() -> None:
    """Populate CRM_FORWARD_TRANSITIONS lazily after the enum is defined."""
    CRM_FORWARD_TRANSITIONS.update({
        JobStatus.QUEUED: {JobStatus.SAVED, JobStatus.APPLIED, JobStatus.REJECTED_BY_ME},
        JobStatus.SAVED: {JobStatus.APPLIED, JobStatus.REJECTED_BY_ME},
        JobStatus.APPLIED: {JobStatus.INTERVIEW, JobStatus.REJECTED_BY_ME, JobStatus.REJECTED_BY_THEM},
        JobStatus.INTERVIEW: {JobStatus.OFFER, JobStatus.REJECTED_BY_ME, JobStatus.REJECTED_BY_THEM},
        JobStatus.OFFER: {JobStatus.DECLINED, JobStatus.APPLIED},  # OFFER → APPLIED for rescinded offers
        JobStatus.DECLINED: set(),
        JobStatus.REJECTED_BY_ME: {JobStatus.QUEUED},                # undo (user changed their mind)
        JobStatus.REJECTED_BY_THEM: set(),                           # terminal — employer's decision
    })


_build_transitions()


def is_legal_crm_transition(from_status: "JobStatus", to_status: "JobStatus") -> bool:
    """True when from_status → to_status is allowed by the CRM lifecycle.

    Same-status transitions are no-ops (returns True). Transitions out of
    ingest-only states (REJECTED, DISCOVERED, legacy apply states) are NOT
    allowed via the CRM — those rows are read-only from the dashboard.
    """
    if from_status == to_status:
        return True
    return to_status in CRM_FORWARD_TRANSITIONS.get(from_status, set())


class Job(Base):
    __tablename__ = "jobs"

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    url = Column(Text, unique=True, nullable=False)
    url_hash = Column(String(64), unique=True, nullable=False)  # SHA-256, fast dedup
    title = Column(Text, nullable=False)
    title_normalized = Column(Text, nullable=False)             # lowercase, stripped
    company = Column(Text, nullable=False)
    company_normalized = Column(Text, nullable=False)           # lowercase, stripped
    location = Column(Text)
    location_normalized = Column(Text)                          # lowercase, stripped
    source = Column(String, nullable=False)                     # 'linkedin_email'|'kalibrr'|'indeed'
    apply_type = Column(String)                                 # set during normalisation (Phase 2+)
    raw_jd = Column(Text)                                       # raw job description HTML
    clean_jd = Column(Text)                                     # stripped plain-text JD
    status = Column(String, nullable=False, default=JobStatus.DISCOVERED)
    rejection_reason = Column(String)                           # e.g. 'title_mismatch'|'location_mismatch'
    retry_count = Column(Integer, nullable=False, default=0)
    next_attempt_at = Column(DateTime)
    claimed_at = Column(DateTime)
    # When the lead was originally posted (NOT when we ingested it). For Gmail-
    # sourced leads, this is the email's internalDate; for scraper-sourced
    # leads it's scrape time. NULL = unknown, treated as old by the Inbox
    # freshness filter so stale rows naturally fall out.
    posted_at = Column(DateTime)
    # Phase 2+ fields (nullable in Phase 1 — set when application is prepared)
    resume_template = Column(String)
    cover_letter = Column(Text)
    screening_answers = Column(Text)                            # JSON blob
    # screening_questions: raw text extracted during enrichment; nullable in Phase 2
    screening_questions = Column(Text)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    applications = relationship("Application", back_populates="job")


class Application(Base):
    __tablename__ = "applications"

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    job_id = Column(String, ForeignKey("jobs.id"), nullable=False)
    resume_template = Column(String, nullable=False)
    cover_letter = Column(Text, nullable=False)
    screening_answers = Column(Text)                            # JSON blob
    submitted_at = Column(DateTime)
    error_log = Column(Text)                                    # JSON blob on failure
    notified_at = Column(DateTime)

    job = relationship("Job", back_populates="applications")


class EligibilityConfigSnapshot(Base):
    """Audit trail of eligibility config changes."""
    __tablename__ = "eligibility_config"

    id = Column(Integer, primary_key=True, autoincrement=True)
    config_json = Column(Text, nullable=False)
    applied_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class AgentConfig(Base):
    """Key-value store for agent runtime state (e.g., gmail_history_id)."""
    __tablename__ = "agent_config"

    key = Column(String, primary_key=True)
    value = Column(Text, nullable=False)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)
