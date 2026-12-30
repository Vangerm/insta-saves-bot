"""End-to-end tests for services: ingest zip -> DB -> page, rebuild rules, Drive sync."""
from __future__ import annotations

import io
import json
import zipfile

import pytest
from sqlalchemy import select

from app import db, enrichment, repo, services
from app import drive as drive_client
from app.models import DriveSource, Page, Source
from app.services import IngestError

NEW_FORMAT = [
    {
        "timestamp": 1790000000,
        "media": [],
        "label_values": [
            {
                "label": "URL",
                "value": "https://www.instagram.com/reel/ABC123/",
                "href": "https://www.instagram.com/reel/ABC123/",
            },
            {"label": "Caption", "value": "Паста с томатами #pasta #ужин"},
            {"label": "Title", "value": "Паста"},
            {
                "title": "Owner",
                "dict": [],
                "label_values": [
                    {"label": "Name", "value": "Мария"},
                    {"label": "Username", "value": "cook_maria"},
                    {"label": "URL", "value": "https://example.com/maria"},
                ],
            },
        ],
    },
    {
        "timestamp": 1790000100,
        "media": [],
        "label_values": [
            {"label": "URL", "value": "https://www.instagram.com/p/DEF456/"},
            {"label": "Caption", "value": "Подборка книг"},
            {"label": "Title", "value": "Книги"},
            {"label": "Owner", "value": "reader"},
        ],
    },
]


def make_zip(posts: list, collections: list | dict | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("your_instagram_activity/saved/saved_posts.json", json.dumps(posts, ensure_ascii=False))
        if collections is not None:
            zf.writestr(
                "your_instagram_activity/saved/saved_collections.json",
                json.dumps(collections, ensure_ascii=False),
            )
    return buf.getvalue()


async def test_ingest_creates_items_and_page(session):
    user = await repo.ensure_user(session, 1001, "tester", "Test")
    result = await services.ingest_zip(session, user, make_zip(NEW_FORMAT), "export.zip")
    assert result["total"] == 2
    assert result["created"] == 2
    assert result["updated"] == 0
    rows = await repo.list_items(session, user.id)
    assert {row.shortcode for row in rows} == {"ABC123", "DEF456"}
    page = await session.get(Page, user.id)
    assert page.version == 1
    assert page.data["meta"]["total"] == 2
    assert "ABC123" in page.html
    assert "Паста с томатами" in page.html
    assert "__DATA_JSON__" not in page.html
    sources = (await session.execute(select(Source).where(Source.user_id == user.id))).scalars().all()
    assert len(sources) == 1 and sources[0].status == "done" and sources[0].item_count == 2

    # Second upload: same shortcode updated, old one pruned (archive is a snapshot).
    new_archive = make_zip(
        [
            {
                **NEW_FORMAT[0],
                "label_values": [
                    {"label": "URL", "value": "https://www.instagram.com/reel/ABC123/"},
                    {"label": "Caption", "value": "Паста с томатами — обновлённый рецепт"},
                    {"label": "Owner", "value": "cook_maria"},
                ],
            }
        ]
    )
    result2 = await services.ingest_zip(session, user, new_archive, "export2.zip")
    assert result2["total"] == 1
    assert result2["created"] == 0
    assert result2["updated"] == 1
    rows = await repo.list_items(session, user.id)
    assert [row.shortcode for row in rows] == ["ABC123"]
    assert "обновлённый" in rows[0].caption
    page = await session.get(Page, user.id)
    assert page.version == 2


async def test_ingest_invalid_zip_records_error(session):
    user = await repo.ensure_user(session, 1002)
    with pytest.raises(IngestError):
        await services.ingest_zip(session, user, b"not a zip", "broken.zip")
    source = (await session.execute(select(Source).where(Source.user_id == user.id))).scalars().one()
    assert source.status == "error"
    assert source.error


async def test_ingest_archive_without_saved_posts(session):
    user = await repo.ensure_user(session, 1003)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("readme.txt", "hello")
    with pytest.raises(IngestError):
        await services.ingest_zip(session, user, buf.getvalue(), "empty.zip")


async def test_rebuild_preserves_curated_categories_and_collections_meta(session):
    user = await repo.ensure_user(session, 1004)
    parsed = [
        drive_parsed("AAA111", "https://www.instagram.com/reel/AAA111/", "Рецепт", ["Гпт"], None),
        drive_parsed("BBB222", "https://www.instagram.com/p/BBB222/", "Новое", ["Новая подборка"], None),
    ]
    await repo.upsert_items(session, user.id, parsed)
    rows = await repo.list_items(session, user.id)
    for row in rows:
        if row.shortcode == "AAA111":
            row.enriched = {
                "title": "Курированный заголовок",
                "type": "Рецепт",
                "summary": "Кратко",
                "tags": ["еда"],
                "category": "ai",
                "sections": [{"kind": "text", "title": "Коротко", "text": "Текст"}],
                "links": [],
                "_v": enrichment.PROMPT_VERSION,
                "_caption_hash": enrichment.caption_hash(row.caption),
            }
    await session.commit()
    previous = {
        "meta": {"total": 1},
        "categories": [
            {"id": "ai", "name": "AI", "icon": "🤖", "color": "#5b5bd6", "soft": "#ecebff", "description": "AI"}
        ],
        "collections": [{"name": "Гпт", "count": 1, "icon": "🤖", "description": "Подборка про AI"}],
        "items": [],
    }
    await repo.repair_legacy_seed_page(session, user.id, "<html>old</html>", previous)

    page = await services.rebuild_page(session, user)
    data = page.data
    ids = [c["id"] for c in data["categories"]]
    assert ids[0] == "ai"
    assert len(ids) >= 3  # ai + mechanical categories for both collections
    by_code = {item["shortcode"]: item for item in data["items"]}
    assert by_code["AAA111"]["category"] == "ai"
    assert by_code["AAA111"]["title"] == "Курированный заголовок"
    assert by_code["AAA111"]["sections"][0]["text"] == "Текст"
    assert by_code["BBB222"]["category"] != "ai"
    coll = {c["name"]: c for c in data["collections"]}
    assert coll["Гпт"]["icon"] == "🤖"
    assert coll["Гпт"]["description"] == "Подборка про AI"
    assert coll["Новая подборка"]["count"] == 1


def drive_parsed(shortcode, url, caption, collections, saved_at):
    from app.schemas import Author, ParsedItem

    return ParsedItem(
        shortcode=shortcode,
        url=url,
        author=Author(username="author", name="Author"),
        caption=caption,
        collections=collections,
        saved_at=saved_at,
    )


async def test_drive_link_and_sync_change_detection(session, monkeypatch):
    user = await repo.ensure_user(session, 1005)
    source = await services.set_drive_link(session, user, "https://drive.google.com/drive/folders/FOLDER_ID_1")
    assert source.kind == "folder"
    assert source.file_id == "FOLDER_ID_1"

    payload = make_zip(NEW_FORMAT)
    calls = {"n": 0}

    async def fake_fetch_latest(target, settings=None):
        calls["n"] += 1
        assert target.kind == "folder"
        assert target.id == "FOLDER_ID_1"
        return drive_client.DriveFile(
            file_id="zip-file-id",
            name="instagram-export.zip",
            data=payload,
            md5="md5-1",
            modified_time="2026-12-30T00:00:00Z",
        )

    monkeypatch.setattr(drive_client, "fetch_latest", fake_fetch_latest)
    first = await services.sync_drive_for_user(user.id)
    assert first["changed"] is True
    assert first["total"] == 2

    second = await services.sync_drive_for_user(user.id)
    assert second["changed"] is False
    assert calls["n"] == 2
    async with db.get_session_factory()() as fresh:
        row = (await fresh.execute(select(DriveSource).where(DriveSource.user_id == user.id))).scalars().one()
        assert row.status == "ok"
        assert row.last_synced_at is not None
        assert row.last_remote_md5 == "md5-1"
        sources = (await fresh.execute(select(Source).where(Source.user_id == user.id, Source.kind == "drive_zip"))).scalars().all()
        assert len(sources) == 1  # unchanged archive does not re-ingest

    async def failing_fetch(target, settings=None):
        raise drive_client.DriveNotConfiguredError("no creds")

    monkeypatch.setattr(drive_client, "fetch_latest", failing_fetch)
    third = await services.sync_drive_for_user(user.id)
    assert third["changed"] is False
    assert third["error"]
    async with db.get_session_factory()() as fresh:
        row = (await fresh.execute(select(DriveSource).where(DriveSource.user_id == user.id))).scalars().one()
        assert row.status == "error"
        assert "не настроен" in (row.error or "")
