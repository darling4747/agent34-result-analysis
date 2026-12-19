"""SQLAlchemy engine, session factory, and Base - SQLite (dev) / PostgreSQL (prod)."""
from __future__ import annotations
import logging
from urllib.parse import urlsplit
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
    # Log sanitized target (never prints password) so deploy logs clearly show what Render parsed
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    raw_pw = parsed.password or ""
    print(
        f"[DB] Connecting -> scheme={parsed.scheme} user={parsed.username} "
        f"host={parsed.hostname} port={parsed.port} db={parsed.path} "
        f"query={parsed.query} raw_pw_len={len(raw_pw)} double_encoded={'%25' in raw_pw}",
        flush=True,
    )
    if host.endswith(".pooler.supabase.com") and parsed.username == "postgres":
        print(
            f"[DB][ERROR] Supabase pooler host '{host}' requires username "
            f"'postgres.<PROJECT_REF>' instead of 'postgres'. Update DATABASE_URL "
            f"in your deployment Environment settings.",
            flush=True,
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

