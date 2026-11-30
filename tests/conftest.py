"""Shared pytest fixtures: an isolated SQLite database and HTTP client."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from app.db import get_session
from app.main import app
from app.models import Base


@pytest.fixture()
def session_factory(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'test.db'}",
        connect_args={"check_same_thread": False, "timeout": 5},
    )

    @event.listens_for(engine, "connect")
    def _wal(dbapi_connection, _record):
        # Match production: WAL lets a preview hold its read snapshot while
        # another connection files, corrects, supplements or revokes.
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.close()

    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False, future=True)
    yield factory
    engine.dispose()


@pytest.fixture()
def client(session_factory):
    def override():
        session = session_factory()
        try:
            yield session
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    app.dependency_overrides[get_session] = override
    # Deliberately not used as a context manager: that would run the app
    # lifespan and create tables on the process-wide default engine.
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture()
def session(session_factory):
    with session_factory() as s:
        yield s
