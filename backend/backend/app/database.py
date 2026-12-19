"""SQLAlchemy engine, session factory, and Base - SQLite (dev) / PostgreSQL (prod)."""
from __future__ import annotations
import logging
from sqlalchemy.engine import make_url
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker, Session
from .config import get_settings

logger = logging.getLogger(__name__)


class Base(DeclarativeBase):
    pass


def _get_engine():
    settings = get_settings()
    url = settings.sqlalchemy_database_url
    if url.startswith("sqlite"):
        eng = create_engine(url, connect_args={"check_same_thread": False})

        @event.listens_for(eng, "connect")
        def _pragmas(dbapi_conn, _):
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()
        return eng
    # Parse with SQLAlchemy's URL parser. Avoid logging any part of DATABASE_URL:
    # it contains credentials, and urllib's .port raises on malformed netlocs.
    try:
        parsed = make_url(url)
    except (ValueError, TypeError) as exc:
        raise ValueError(
            "DATABASE_URL is malformed. Set it to a PostgreSQL URL such as "
            "postgresql://USER:PASSWORD@HOST:5432/DATABASE (URL-encode special "
            "characters in the password)."
        ) from exc
    host = (parsed.host or "").lower()
    if host.endswith(".pooler.supabase.com") and parsed.username == "postgres":
        logger.warning(
            "Supabase pooler URLs usually require username 'postgres.<PROJECT_REF>'; "
            "check DATABASE_URL in the deployment environment."
        )

    # PostgreSQL with connection pooling (sized safely for Supabase Session Pooler)
    return create_engine(
        url,
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=5,
        pool_recycle=1800,
    )


engine = _get_engine()
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


def get_db():
    db: Session = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db() -> None:
    """Create all tables (idempotent) and auto-migrate missing user columns."""
    from . import models  # noqa: F401
    Base.metadata.create_all(bind=engine)

    # Lightweight migration for pre-existing 'users' table
    from sqlalchemy import inspect
    inspector = inspect(engine)
    if "users" in inspector.get_table_names():
        existing_cols = {c["name"] for c in inspector.get_columns("users")}
        is_postgres = engine.dialect.name == "postgresql"
        mfa_cols = [
            ("mfa_enabled", "BOOLEAN DEFAULT FALSE NOT NULL"),
            ("mfa_secret_encrypted", "VARCHAR(512) NULL"),
            ("mfa_pending_secret_encrypted", "VARCHAR(512) NULL"),
            ("mfa_verified_at", "TIMESTAMP WITH TIME ZONE NULL" if is_postgres else "DATETIME NULL"),
            ("mfa_enabled_at", "TIMESTAMP WITH TIME ZONE NULL" if is_postgres else "DATETIME NULL"),
        ]
        with engine.begin() as conn:
            for col_name, col_def in mfa_cols:
                if col_name not in existing_cols:
                    if is_postgres:
                        conn.execute(text(f"ALTER TABLE users ADD COLUMN IF NOT EXISTS {col_name} {col_def};"))
                    else:
                        conn.execute(text(f"ALTER TABLE users ADD COLUMN {col_name} {col_def};"))

