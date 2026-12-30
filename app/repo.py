"""Repository layer: thin async helpers over SQLAlchemy sessions.

Implemented by the DB workstream. All functions accept an AsyncSession and do
NOT commit unless stated; callers commit (or functions commit explicitly —
document it).
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from .models import DriveSource, Item, Page, Source, User
from .schemas import ParsedItem


async def ensure_user(
    session: AsyncSession, telegram_id: int, username: str | None = None, first_name: str | None = None
) -> User:
    """Return existing user or create one with a fresh random page_token. Commits."""
    raise NotImplementedError


async def update_user_profile(
    session: AsyncSession, user: User, username: str | None, first_name: str | None
) -> User:
    """Refresh username/first_name when changed. Commits."""
    raise NotImplementedError


async def get_user_by_telegram_id(session: AsyncSession, telegram_id: int) -> User | None:
    raise NotImplementedError


async def get_user_by_token(session: AsyncSession, token: str) -> User | None:
    raise NotImplementedError


async def upsert_items(session: AsyncSession, user_id: int, items: list[ParsedItem]) -> tuple[int, int]:
    """Insert/update items by (user_id, shortcode). Keeps existing `enriched` cache.
    Returns (created, updated). Commits."""
    raise NotImplementedError


async def list_items(session: AsyncSession, user_id: int) -> list[Item]:
    raise NotImplementedError


async def save_page(session: AsyncSession, user_id: int, data: dict, html: str) -> Page:
    """Create or replace the user's page, bumping version. Commits."""
    raise NotImplementedError


async def get_page_by_token(session: AsyncSession, token: str) -> tuple[User, Page] | None:
    raise NotImplementedError


async def repair_legacy_seed_page(session: AsyncSession, user_id: int, html: str, data: dict) -> Page:
    """Store a pre-built page (used once for the owner's existing page). Commits."""
    raise NotImplementedError


async def add_source(
    session: AsyncSession,
    user_id: int,
    kind: str,
    *,
    original_name: str | None = None,
    size_bytes: int | None = None,
    sha256: str | None = None,
    source_url: str | None = None,
    status: str = "done",
    error: str | None = None,
    item_count: int = 0,
) -> Source:
    """Record an ingest attempt. Commits."""
    raise NotImplementedError


async def get_drive_source(session: AsyncSession, user_id: int) -> DriveSource | None:
    raise NotImplementedError


async def set_drive_source(
    session: AsyncSession, user_id: int, url: str, kind: str, file_id: str | None = None
) -> DriveSource:
    """Create or replace the single drive source for a user (resets status to pending). Commits."""
    raise NotImplementedError


async def delete_drive_source(session: AsyncSession, user_id: int) -> bool:
    raise NotImplementedError


async def list_active_drive_sources(session: AsyncSession) -> list[DriveSource]:
    raise NotImplementedError


async def update_drive_state(session: AsyncSession, source_id: int, **fields) -> DriveSource | None:
    """Update arbitrary DriveSource columns, including last_checked_at etc. Commits."""
    raise NotImplementedError


async def latest_source(session: AsyncSession, user_id: int) -> Source | None:
    raise NotImplementedError
