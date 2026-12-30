"""Application services: ingest archives, rebuild pages, sync Drive."""
from __future__ import annotations

import asyncio
import hashlib
import logging
from datetime import UTC, datetime

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from . import drive as drive_client
from . import enrichment, repo
from .config import Settings, get_settings
from .models import DriveSource, Item, Page, User
from .page import build_page_data, page_to_dict, render_page_html
from .parser import ExportError, parse_export_zip
from .schemas import Author, ParsedItem

log = logging.getLogger(__name__)


class IngestError(Exception):
    """User-facing ingest failure."""


class DriveSetupError(Exception):
    """User-facing drive setup failure."""


def _now() -> datetime:
    return datetime.now(UTC)


def _run_parser(data: bytes, settings: Settings):
    return parse_export_zip(
        data,
        max_unpacked_bytes=settings.max_unpacked_bytes,
        max_entries=settings.max_zip_entries,
    )


async def ingest_zip(
    session: AsyncSession,
    user: User,
    data: bytes,
    filename: str,
    *,
    kind: str = "zip_upload",
    source_url: str | None = None,
) -> dict:
    """Parse a zip, upsert the items, record the source and rebuild the page.

    Returns {"total", "created", "updated", "page_url"}. Raises IngestError with
    a human readable (Russian) message on invalid archives.
    """
    settings = get_settings()
    digest = hashlib.sha256(data).hexdigest()
    try:
        archive = await asyncio.to_thread(_run_parser, data, settings)
    except ExportError as exc:
        await repo.add_source(
            session,
            user.id,
            kind,
            original_name=filename,
            size_bytes=len(data),
            sha256=digest,
            source_url=source_url,
            status="error",
            error=str(exc)[:1000],
        )
        raise IngestError(str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        log.exception("Unexpected parser failure for %s", filename)
        await repo.add_source(
            session,
            user.id,
            kind,
            original_name=filename,
            size_bytes=len(data),
            sha256=digest,
            source_url=source_url,
            status="error",
            error=f"Внутренняя ошибка разбора: {exc}"[:1000],
        )
        raise IngestError("Не удалось разобрать архив. Проверьте, что это zip официальной выгрузки Instagram.") from exc

    items: list[ParsedItem] = archive.items
    if not items:
        message = "В архиве не найдено сохранёнок (saved_posts.json пуст или не распознан)."
        await repo.add_source(
            session,
            user.id,
            kind,
            original_name=filename,
            size_bytes=len(data),
            sha256=digest,
            source_url=source_url,
            status="error",
            error=message,
        )
        raise IngestError(message)

    created, updated = await repo.upsert_items(session, user.id, items)
    # The export is a full snapshot: items the user has un-saved disappear.
    keep = [item.shortcode for item in items]
    await session.execute(
        delete(Item).where(Item.user_id == user.id, Item.shortcode.notin_(keep))
    )
    await session.commit()
    await repo.add_source(
        session,
        user.id,
        kind,
        original_name=filename,
        size_bytes=len(data),
        sha256=digest,
        source_url=source_url,
        status="done",
        item_count=len(items),
    )
    await rebuild_page(session, user)
    return {
        "total": len(items),
        "created": created,
        "updated": updated,
        "page_url": page_url(user),
    }


def page_url(user: User, settings: Settings | None = None) -> str:
    settings = settings or get_settings()
    return f"{settings.public_base_url.rstrip('/')}/p/{user.page_token}"


def upload_url(user: User, settings: Settings | None = None) -> str:
    settings = settings or get_settings()
    return f"{settings.public_base_url.rstrip('/')}/u/{user.page_token}"


def _row_to_parsed(item: Item) -> ParsedItem:
    return ParsedItem(
        shortcode=item.shortcode,
        url=item.url,
        author=Author(
            username=item.author_username or "",
            name=item.author_name or "",
            url=item.author_url or "",
        ),
        caption=item.caption or "",
        saved_at=item.saved_at,
        collections=list(item.collections or []),
        hashtags=list(item.hashtags or []),
    )


async def rebuild_page(session: AsyncSession, user: User) -> Page:
    """Rebuild the user's page from DB items, preserving prior categories,
    collections metadata and cached LLM enrichment when available."""
    rows = await repo.list_items(session, user.id)
    parsed = [_row_to_parsed(row) for row in rows]

    previous = await session.get(Page, user.id)
    previous_data = previous.data if previous and isinstance(previous.data, dict) else {}
    previous_categories = previous_data.get("categories") if previous else None
    previous_collections = previous_data.get("collections") if previous else None

    enrichment_items = {
        row.shortcode: row.enriched for row in rows if isinstance(row.enriched, dict) and row.enriched.get("title")
    }

    if enrichment.is_enabled():
        try:
            fresh = await enrichment.enrich_items(session, rows)
            enrichment_items.update(fresh)
        except Exception:  # noqa: BLE001
            log.exception("Enrichment step failed; building mechanical page")

    latest_date = max((row.saved_at for row in rows if row.saved_at), default=None)
    sources = await repo.latest_source(session, user.id)
    source_zip = (sources.original_name if sources else "") or ""
    export_date = (latest_date.isoformat() if latest_date else None) or _now().date().isoformat()

    merged_categories: list[dict] | None = None
    if enrichment_items and previous_categories:
        # Keep the curated categories, but also add mechanical categories for
        # collections that weren't in the curated taxonomy.
        mechanical = build_page_data(parsed, export_date="2026-01-01")
        known_ids = {item.get("id") for item in previous_categories if isinstance(item, dict)}
        extra = [c.model_dump() for c in mechanical.categories if c.id not in known_ids]
        merged_categories = list(previous_categories) + extra

    page_data = build_page_data(
        parsed,
        export_date=export_date,
        source_zip=source_zip,
        enrichment_items=enrichment_items,
        enrichment_categories=merged_categories if merged_categories is not None else previous_categories,
        collections_meta=previous_collections,
    )
    html = render_page_html(page_data)
    data = page_to_dict(page_data)
    return await repo.save_page(session, user.id, data, html)


# --------------------------------------------------------------------------- Drive


async def set_drive_link(session: AsyncSession, user: User, url: str) -> DriveSource:
    try:
        target = drive_client.parse_drive_link(url.strip())
    except drive_client.DriveError as exc:
        raise DriveSetupError(str(exc)) from exc
    return await repo.set_drive_source(session, user.id, url.strip(), target.kind, target.id)


def _spawn(coro) -> None:
    """Fire-and-forget task that keeps a strong reference."""
    task = asyncio.create_task(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)


_background: set[asyncio.Task] = set()


async def sync_drive_for_user(user_id: int) -> dict:
    """Pull the newest zip from the user's Drive source and ingest if changed.
    Opens its own session. Never raises for user-facing errors — records them."""
    from .db import get_session_factory

    settings = get_settings()
    async with get_session_factory()() as session:
        source = await repo.get_drive_source(session, user_id)
        if source is None:
            return {"changed": False, "error": "Источник Google Drive не настроен"}
        if source.status == "disabled":
            return {"changed": False, "error": "Источник отключён"}
        user = await session.get(User, user_id)
        if user is None:
            return {"changed": False, "error": "Пользователь не найден"}

        await repo.update_drive_state(session, source.id, last_checked_at=_now(), status="checking", error=None)
        try:
            target = drive_client.DriveTarget(kind=source.kind, id=source.file_id or drive_client.parse_drive_link(source.url).id)
            remote = await drive_client.fetch_latest(target, settings=settings)
        except drive_client.DriveNotConfiguredError:
            await repo.update_drive_state(
                session, source.id, status="error",
                error="Google Drive не настроен на сервере (нужен сервисный аккаунт или API-ключ).",
            )
            return {"changed": False, "error": "Google Drive не настроен на сервере"}
        except Exception as exc:  # noqa: BLE001
            log.warning("Drive fetch failed for user %s: %s", user_id, exc)
            await repo.update_drive_state(session, source.id, status="error", error=str(exc)[:1000])
            return {"changed": False, "error": str(exc)}

        fingerprint = remote.md5 or hashlib.sha256(remote.data).hexdigest()
        if (
            source.last_remote_md5
            and source.last_remote_md5 == fingerprint
            and source.status in {"ok", "checking"}
            and source.last_synced_at is not None
        ):
            await repo.update_drive_state(
                session, source.id, status="ok", error=None,
                last_checked_at=_now(), last_remote_modified=remote.modified_time,
            )
            return {"changed": False, "error": None, "file": remote.name}

        try:
            result = await ingest_zip(
                session, user, remote.data, remote.name, kind="drive_zip", source_url=source.url
            )
        except IngestError as exc:
            await repo.update_drive_state(
                session, source.id, status="error", error=str(exc)[:1000],
                last_checked_at=_now(), last_remote_md5=fingerprint,
                last_remote_modified=remote.modified_time,
            )
            return {"changed": False, "error": str(exc)}

        await repo.update_drive_state(
            session, source.id, status="ok", error=None,
            last_checked_at=_now(), last_synced_at=_now(),
            last_remote_md5=fingerprint, last_remote_modified=remote.modified_time,
        )
        return {"changed": True, "error": None, "file": remote.name, **result}


async def sync_all_drive_sources() -> None:
    from .db import get_session_factory

    log.info("Daily drive sync started")
    async with get_session_factory()() as session:
        sources = await repo.list_active_drive_sources(session)
        user_ids = [source.user_id for source in sources]
    for user_id in user_ids:
        try:
            result = await sync_drive_for_user(user_id)
            log.info("Drive sync user=%s result=%s", user_id, {k: v for k, v in result.items() if k != "page_url"})
        except Exception:  # noqa: BLE001
            log.exception("Drive sync failed for user %s", user_id)
    log.info("Daily drive sync finished (%s sources)", len(user_ids))


def schedule_drive_sync(user_id: int) -> None:
    _spawn(sync_drive_for_user(user_id))


async def drive_status(session: AsyncSession, user_id: int) -> dict:
    source = await repo.get_drive_source(session, user_id)
    if source is None:
        return {"configured": False}
    return {
        "configured": True,
        "url": source.url,
        "kind": source.kind,
        "status": source.status,
        "error": source.error,
        "last_checked_at": source.last_checked_at.isoformat() if source.last_checked_at else None,
        "last_synced_at": source.last_synced_at.isoformat() if source.last_synced_at else None,
        "last_remote_modified": source.last_remote_modified,
    }
