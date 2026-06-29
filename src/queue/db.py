from pathlib import Path

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from src.queue.models import Base

# Import all ORM models here so Base.metadata knows about every table
# before init_db() calls Base.metadata.create_all().
# Adding a new model? Import it here.
import src.audit_log  # noqa: F401, E402
import src.scheduler  # noqa: F401, E402 — registers SchedulerRun

_engine: AsyncEngine | None = None


def get_engine(db_path: str = "data/jobs.db") -> AsyncEngine:
    """Return the singleton async engine, creating it if needed."""
    global _engine
    if _engine is None:
        db_file = Path(db_path)
        # T-01-01: create data/ with restricted permissions (not world-readable).
        # mkdir mode is subject to umask; chmod enforces the intended permissions.
        # Only chmod directories we create (skip pre-existing system dirs like /tmp).
        parent = db_file.parent
        dir_existed = parent.exists()
        parent.mkdir(parents=True, exist_ok=True)
        if not dir_existed:
            parent.chmod(0o700)
        _engine = create_async_engine(
            f"sqlite+aiosqlite:///{db_path}",
            echo=False,
            connect_args={"check_same_thread": False, "timeout": 30},
        )
    return _engine


async def init_db(db_path: str = "data/jobs.db") -> None:
    """Create all tables and enable WAL mode. Call once at startup."""
    # Reset singleton so tests can use different db_path values
    global _engine
    _engine = None

    engine = get_engine(db_path)
    async with engine.begin() as conn:
        # WAL mode: allows concurrent reads during writes (required for multi-reader access)
        await conn.execute(text("PRAGMA journal_mode=WAL"))
        # T-01-03: foreign_keys=ON enforces referential integrity without shell exposure
        await conn.execute(text("PRAGMA foreign_keys=ON"))
        await conn.run_sync(Base.metadata.create_all)
        # Lightweight in-place migrations for columns added after the initial
        # table was created. SQLite can't ALTER TABLE ADD COLUMN inside a
        # transaction safely with our older rows present, so we run an idempotent
        # check per added column. Keep this list short and rare.
        await _ensure_column(conn, "jobs", "posted_at", "DATETIME")

        # Partial unique index for notify-dedup. Without this, two concurrent
        # /ingest-lead calls can both pass the "already notified" check and
        # both insert an audit row + fire Telegram. The index makes the
        # second insert raise IntegrityError, which the notify helper catches.
        await conn.execute(text(
            "CREATE UNIQUE INDEX IF NOT EXISTS audit_notified_unique "
            "ON audit_log(job_id) WHERE event = 'NOTIFIED'"
        ))


async def _ensure_column(conn, table: str, column: str, ddl_type: str) -> None:  # type: ignore[no-untyped-def]
    """Idempotent `ALTER TABLE ADD COLUMN` for SQLite — no-op if column exists."""
    cols = (await conn.execute(text(f"PRAGMA table_info({table})"))).all()
    if any(row[1] == column for row in cols):
        return
    await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl_type}"))


def get_session_factory(db_path: str = "data/jobs.db") -> sessionmaker:  # type: ignore[type-arg]
    """Return an async session factory for use in services."""
    engine = get_engine(db_path)
    return sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
