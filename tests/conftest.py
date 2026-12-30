"""Shared pytest fixtures for database-backed tests.

Connection URL resolution: TEST_DATABASE_URL first, then DATABASE_URL.
The schema is ensured once per test session by running ``alembic upgrade head``
(falling back to ``Base.metadata.create_all`` if migrations cannot run), and
every test starts with empty tables.
"""
from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from sqlalchemy import NullPool, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.models import Base

PROJECT_ROOT = Path(__file__).resolve().parents[1]
TABLES = ("users", "sources", "items", "pages", "drive_sources")


def _normalize_async_url(url: str) -> str:
    if url.startswith("postgres://"):
        return "postgresql+asyncpg://" + url[len("postgres://") :]
    for prefix in ("postgresql://", "postgresql+psycopg2://", "postgresql+psycopg://"):
        if url.startswith(prefix):
            return "postgresql+asyncpg://" + url[len(prefix) :]
    return url


@pytest.fixture(scope="session")
def database_url() -> str:
    raw = (os.getenv("TEST_DATABASE_URL") or os.getenv("DATABASE_URL") or "").strip()
    if not raw:
        pytest.skip("TEST_DATABASE_URL / DATABASE_URL is not set; skipping database tests")
    return _normalize_async_url(raw)


def _run_alembic_upgrade(url: str) -> None:
    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url)
    previous = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = url
    try:
        command.upgrade(cfg, "head")
    finally:
        if previous is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = previous


async def _run_create_all(url: str) -> None:
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
    finally:
        await engine.dispose()


@pytest.fixture(scope="session")
def _schema(database_url: str) -> None:
    try:
        _run_alembic_upgrade(database_url)
    except Exception:
        asyncio.run(_run_create_all(database_url))


@pytest_asyncio.fixture
async def engine(database_url: str, _schema: None) -> AsyncIterator[AsyncEngine]:
    eng = create_async_engine(database_url, pool_pre_ping=True)
    try:
        yield eng
    finally:
        await eng.dispose()


@pytest.fixture
def session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


@pytest_asyncio.fixture
async def session(engine: AsyncEngine, session_factory: async_sessionmaker[AsyncSession]) -> AsyncIterator[AsyncSession]:
    """Fresh AsyncSession with all tables truncated for test independence."""
    async with engine.begin() as connection:
        await connection.execute(
            text(f"TRUNCATE TABLE {', '.join(TABLES)} RESTART IDENTITY CASCADE")
        )
    async with session_factory() as sess:
        yield sess


@pytest_asyncio.fixture
async def db_session(session: AsyncSession) -> AsyncIterator[AsyncSession]:
    """Alias of ``session`` so test modules can pick either name."""
    yield session
