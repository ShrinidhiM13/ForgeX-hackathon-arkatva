"""SQLAlchemy database engine, session management, and helpers."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Generator

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, scoped_session, sessionmaker
from sqlalchemy.pool import StaticPool


class Base(DeclarativeBase):
    """Base declarative class for all DischargeLoop ORM models."""


def create_db_engine(database_url: str) -> Engine:
    """Create a SQLAlchemy engine tuned for MySQL/MariaDB or SQLite tests."""
    if database_url.startswith("sqlite"):
        kwargs: dict = {
            "connect_args": {"check_same_thread": False},
            "future": True,
        }
        if ":memory:" in database_url:
            kwargs["poolclass"] = StaticPool
        engine = create_engine(database_url, **kwargs)

        @event.listens_for(engine, "connect")
        def _set_sqlite_pragma(dbapi_connection, _connection_record):
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        return engine

    return create_engine(
        database_url,
        pool_pre_ping=True,
        pool_recycle=120,
        pool_size=4,
        max_overflow=8,
        connect_args={"connect_timeout": 6, "read_timeout": 20, "write_timeout": 20},
        future=True,
    )


class DatabaseManager:
    """Holds the active engine and scoped session factory for a Flask app."""

    def __init__(self, database_url: str) -> None:
        self.engine = create_db_engine(database_url)
        self._session_factory = sessionmaker(
            bind=self.engine,
            autoflush=False,
            autocommit=False,
            expire_on_commit=False,
        )
        self.Session = scoped_session(self._session_factory)

    def create_all(self) -> None:
        """Create any missing tables idempotently from ORM metadata."""
        import dischargeloop.models  # noqa: F401

        Base.metadata.create_all(self.engine)

    def get_session(self) -> Session:
        """Return the current scoped session."""
        return self.Session()

    def remove_session(self) -> None:
        """Remove scoped session at end of request or worker job."""
        self.Session.remove()

    @contextmanager
    def session_scope(self) -> Generator[Session, None, None]:
        """Provide a standalone transactional session for background jobs/CLI."""
        session = self._session_factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()
