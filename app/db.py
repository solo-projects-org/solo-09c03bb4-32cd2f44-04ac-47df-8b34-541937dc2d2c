"""Database engine and session management."""

from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from .models import Base

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = BASE_DIR / "data" / "lab.db"
DATABASE_URL = os.getenv("DATABASE_URL", f"sqlite:///{DEFAULT_DB_PATH}")


def _ensure_sqlite_directory(url: str) -> None:
    if not url.startswith("sqlite:///") or url == "sqlite:///:memory:":
        return
    path = Path(url[len("sqlite:///") :])
    path.parent.mkdir(parents=True, exist_ok=True)


connect_args = (
    {"check_same_thread": False, "timeout": 30}
    if DATABASE_URL.startswith("sqlite")
    else {}
)
engine = create_engine(DATABASE_URL, connect_args=connect_args, future=True)


if DATABASE_URL.startswith("sqlite"):

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, _connection_record):  # pragma: no cover
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.close()


SessionLocal = sessionmaker(bind=engine, expire_on_commit=False, future=True)


def init_db() -> None:
    Base.metadata.create_all(bind=engine)


def get_session():
    """Request-scoped session.

    Write endpoints commit explicitly so a failed commit is still reported to
    the caller; this dependency only guarantees rollback on error and close.
    """

    session = SessionLocal()
    try:
        yield session
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@contextmanager
def read_snapshot(session: Session):
    """Run a read-only batch against one pinned database snapshot.

    SQLite starts a transaction lazily and only pins its snapshot at the first
    actual read, so issuing several SELECTs does not by itself guarantee they
    all see one committed state: a concurrent writer could commit in between.
    ``BEGIN`` followed by a probe read pins the snapshot at that instant.  In
    WAL mode — enabled at connect time for SQLite — readers and writers do not
    block each other, so records may still be filed, corrected, supplemented
    and revoked while a preview is in progress; the preview just keeps seeing
    the state committed when it started.

    Ending the transaction expires ORM objects loaded inside it, so they are
    expunged first: callers keep detached instances whose loaded values are
    exactly what the snapshot contained.  Preview models have no lazy
    relationships, so a full evaluation loads every column it needs.

    The SQLite path is the supported deployment.  On other engines the
    transaction starts at the first statement and consistency follows that
    backend's isolation level.
    """

    bind = session.get_bind()
    if bind.dialect.name == "sqlite":
        connection = session.connection()
        dbapi_connection = connection.connection.dbapi_connection
        if not dbapi_connection.in_transaction:
            # Explicitly open the read transaction now; a later implicit BEGIN
            # would pin a state that is no longer the one at preview start.
            connection.exec_driver_sql("BEGIN")
        connection.exec_driver_sql("SELECT 1")
        try:
            yield session
        finally:
            # Roll back rather than commit: this is a read-only snapshot.  Do
            # not expire the caller's objects while ending it; they were
            # loaded from this exact snapshot and reloading them afterwards
            # could observe a newer commit on another connection.
            session.expunge_all()
            session.rollback()
        return
    try:
        yield session
    finally:
        session.rollback()
