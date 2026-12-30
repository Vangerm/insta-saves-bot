"""Repository layer: thin async helpers over SQLAlchemy sessions.

Implemented by the DB workstream. Every function accepts an AsyncSession.
Read-only helpers leave the transaction alone; every function that mutates data
commits explicitly (noted in its docstring), so callers do not need to commit.
Returned ORM instances are refreshed after commit so their attributes are
safe to read even when the session expires on commit.
"""
from __future__ import annotations

import secrets
from datetime import UTC, datetime

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from .models import DriveSource, Item, Page, Source, User
from .schemas import ParsedItem

_USERS = User.__table__
_ITEMS = Item.__table__
_PAGES = Page.__table__
_DRIVE_SOURCES = DriveSource.__table__

_IMMUTABLE_DRIVE_FIELDS = frozenset({"id", "user_id", "created_at"})


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _apply_profile(user: User, username: str | None, first_name: str | None) -> bool:
    """Update profile fields that were passed in and actually changed."""
    changed = False
    if username is not None and username != user.username:
        user.username = username
        changed = True
    if first_name is not None and first_name != user.first_name:
        user.first_name = first_name
        changed = True
    if changed:
        user.updated_at = _utcnow()
    return changed


async def ensure_user(
    session: AsyncSession, telegram_id: int, username: str | None = None, first_name: str | None = None
) -> User:
    """Return existing user or create one with a fresh random page_token. Commits."""
    stmt = (
        pg_insert(_USERS)
        .values(
            telegram_id=telegram_id,
            username=username,
            first_name=first_name,
            page_token=secrets.token_urlsafe(24),
        )
        .on_conflict_do_nothing(index_elements=[_USERS.c.telegram_id])
        .returning(_USERS.c.id)
    )
    inserted_id = (await session.execute(stmt)).scalar_one_or_none()
    if inserted_id is not None:
        await session.commit()
        return await session.get(User, inserted_id)

    user = (
        await session.execute(select(User).where(User.telegram_id == telegram_id))
    ).scalar_one()
    _apply_profile(user, username, first_name)
    await session.commit()
    await session.refresh(user)
    return user


async def update_user_profile(
    session: AsyncSession, user: User, username: str | None, first_name: str | None
) -> User:
    """Refresh username/first_name when changed. Commits."""
    _apply_profile(user, username, first_name)
    await session.commit()
    await session.refresh(user)
    return user


async def get_user_by_telegram_id(session: AsyncSession, telegram_id: int) -> User | None:
    return await session.scalar(select(User).where(User.telegram_id == telegram_id))


async def get_user_by_token(session: AsyncSession, token: str) -> User | None:
    return await session.scalar(select(User).where(User.page_token == token))


async def upsert_items(session: AsyncSession, user_id: int, items: list[ParsedItem]) -> tuple[int, int]:
    """Insert/update items by (user_id, shortcode). Keeps existing `enriched` cache.
    Returns (created, updated). Commits."""
    if not items:
        return (0, 0)

    # A single INSERT ... ON CONFLICT statement cannot touch the same row twice.
    deduped: dict[str, ParsedItem] = {}
    for item in items:
        deduped[item.shortcode] = item

    rows = [
        {
            "user_id": user_id,
            "shortcode": item.shortcode,
            "url": item.url,
            "author_username": item.author.username or "",
            "author_name": item.author.name or "",
            "author_url": item.author.url or "",
            "caption": item.caption or "",
            "saved_at": item.saved_at,
            "collections": list(item.collections),
            "hashtags": item.normalized_hashtags(),
            "raw": item.model_dump(mode="json"),
        }
        for item in deduped.values()
    ]

    existing = set(
        (
            await session.execute(
                select(Item.shortcode).where(
                    Item.user_id == user_id,
                    Item.shortcode.in_(list(deduped)),
                )
            )
        )
        .scalars()
        .all()
    )

    stmt = pg_insert(_ITEMS).values(rows)
    stmt = stmt.on_conflict_do_update(
        constraint="uq_items_user_shortcode",
        set_={
            "url": stmt.excluded.url,
            "author_username": stmt.excluded.author_username,
            "author_name": stmt.excluded.author_name,
            "author_url": stmt.excluded.author_url,
            "caption": stmt.excluded.caption,
            "saved_at": stmt.excluded.saved_at,
            "collections": stmt.excluded.collections,
            "hashtags": stmt.excluded.hashtags,
            "raw": stmt.excluded.raw,
            "updated_at": func.now(),
        },
    )
    await session.execute(stmt)
    await session.commit()
    updated = len(existing)
    return (len(rows) - updated, updated)


async def list_items(session: AsyncSession, user_id: int) -> list[Item]:
    stmt = (
        select(Item)
        .where(Item.user_id == user_id)
        .order_by(Item.saved_at.desc().nulls_last(), Item.id.desc())
        .execution_options(populate_existing=True)
    )
    return list((await session.scalars(stmt)).all())


async def save_page(session: AsyncSession, user_id: int, data: dict, html: str) -> Page:
    """Create or replace the user's page, bumping version. Commits."""
    stmt = pg_insert(_PAGES).values(user_id=user_id, data=data, html=html, version=1)
    stmt = stmt.on_conflict_do_update(
        index_elements=[_PAGES.c.user_id],
        set_={
            "data": stmt.excluded.data,
            "html": stmt.excluded.html,
            "version": _PAGES.c.version + 1,
            "updated_at": func.now(),
        },
    )
    await session.execute(stmt)
    await session.commit()
    return await session.get(Page, user_id, populate_existing=True)


async def get_page_by_token(session: AsyncSession, token: str) -> tuple[User, Page] | None:
    row = (
        await session.execute(
            select(User, Page)
            .join(Page, Page.user_id == User.id)
            .where(User.page_token == token)
        )
    ).first()
    if row is None:
        return None
    return (row[0], row[1])


async def repair_legacy_seed_page(session: AsyncSession, user_id: int, html: str, data: dict) -> Page:
    """Store a pre-built page (used once for the owner's existing page). Commits.

    Creates the row at version 1; if a page already exists it is replaced and
    its version is bumped so clients notice the new content.
    """
    stmt = pg_insert(_PAGES).values(user_id=user_id, data=data, html=html, version=1)
    stmt = stmt.on_conflict_do_update(
        index_elements=[_PAGES.c.user_id],
        set_={
            "data": stmt.excluded.data,
            "html": stmt.excluded.html,
            "version": _PAGES.c.version + 1,
            "updated_at": func.now(),
        },
    )
    await session.execute(stmt)
    await session.commit()
    return await session.get(Page, user_id, populate_existing=True)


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
    source = Source(
        user_id=user_id,
        kind=kind,
        original_name=original_name,
        size_bytes=size_bytes,
        sha256=sha256,
        source_url=source_url,
        status=status,
        error=error,
        item_count=item_count,
        processed_at=_utcnow() if status != "pending" else None,
    )
    session.add(source)
    await session.commit()
    await session.refresh(source)
    return source


async def get_drive_source(session: AsyncSession, user_id: int) -> DriveSource | None:
    return await session.scalar(
        select(DriveSource)
        .where(DriveSource.user_id == user_id)
        .execution_options(populate_existing=True)
    )


async def set_drive_source(
    session: AsyncSession, user_id: int, url: str, kind: str, file_id: str | None = None
) -> DriveSource:
    """Create or replace the single drive source for a user (resets status to pending). Commits."""
    stmt = pg_insert(_DRIVE_SOURCES).values(
        user_id=user_id,
        url=url,
        kind=kind,
        file_id=file_id,
        status="pending",
        error=None,
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=[_DRIVE_SOURCES.c.user_id],
        set_={
            "url": stmt.excluded.url,
            "kind": stmt.excluded.kind,
            "file_id": stmt.excluded.file_id,
            "status": "pending",
            "error": None,
            "last_checked_at": None,
            "last_synced_at": None,
            "last_remote_md5": None,
            "last_remote_modified": None,
            "updated_at": func.now(),
        },
    )
    await session.execute(stmt)
    await session.commit()
    return (
        await session.execute(
            select(DriveSource)
            .where(DriveSource.user_id == user_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()


async def delete_drive_source(session: AsyncSession, user_id: int) -> bool:
    result = await session.execute(
        delete(DriveSource).where(DriveSource.user_id == user_id)
    )
    await session.commit()
    return bool(result.rowcount)


async def list_active_drive_sources(session: AsyncSession) -> list[DriveSource]:
    stmt = (
        select(DriveSource)
        .where(DriveSource.status != "disabled")
        .order_by(DriveSource.id)
        .execution_options(populate_existing=True)
    )
    return list((await session.scalars(stmt)).all())


async def update_drive_state(session: AsyncSession, source_id: int, **fields) -> DriveSource | None:
    """Update arbitrary DriveSource columns, including last_checked_at etc. Commits."""
    source = await session.get(DriveSource, source_id)
    if source is None:
        return None

    columns = set(_DRIVE_SOURCES.c.keys())
    for name, value in fields.items():
        if name in _IMMUTABLE_DRIVE_FIELDS or name not in columns:
            raise ValueError(f"Invalid DriveSource field: {name}")
        setattr(source, name, value)
    source.updated_at = _utcnow()
    await session.commit()
    await session.refresh(source)
    return source


async def latest_source(session: AsyncSession, user_id: int) -> Source | None:
    stmt = (
        select(Source)
        .where(Source.user_id == user_id)
        .order_by(Source.created_at.desc(), Source.id.desc())
        .limit(1)
    )
    return await session.scalar(stmt)
