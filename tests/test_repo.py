"""Repository contract tests against a real PostgreSQL database."""
from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app import repo
from app.models import DriveSource, Item, Page, Source, User
from app.schemas import Author, ParsedItem


def make_item(shortcode: str = "abc", **overrides) -> ParsedItem:
    data = {
        "shortcode": shortcode,
        "url": f"https://www.instagram.com/p/{shortcode}/",
        "author": Author(username="alice", name="Alice", url="https://instagram.com/alice"),
        "caption": "Hello #Travel",
        "saved_at": date(2025, 5, 1),
        "collections": ["Trips"],
        "hashtags": ["#Travel"],
    }
    data.update(overrides)
    return ParsedItem(**data)


async def make_user(session: AsyncSession, telegram_id: int = 1001, **kwargs) -> User:
    return await repo.ensure_user(session, telegram_id, kwargs.get("username"), kwargs.get("first_name"))


# --- users -----------------------------------------------------------------


async def test_ensure_user_creates_with_token(session: AsyncSession) -> None:
    user = await repo.ensure_user(session, 1001, "alice", "Alice")

    assert user.id is not None
    assert user.telegram_id == 1001
    assert user.username == "alice"
    assert user.first_name == "Alice"
    assert isinstance(user.page_token, str)
    assert len(user.page_token) >= 32
    assert user.created_at is not None
    assert user.updated_at is not None


async def test_ensure_user_idempotent_and_updates_changed_profile(session: AsyncSession) -> None:
    first = await repo.ensure_user(session, 1001, "alice", "Alice")
    token = first.page_token

    # Same telegram_id returns the same row and keeps the token; None does not wipe fields.
    second = await repo.ensure_user(session, 1001)
    assert second.id == first.id
    assert second.page_token == token
    assert second.username == "alice"
    assert second.first_name == "Alice"

    third = await repo.ensure_user(session, 1001, "alice_new", "Alice New")
    assert third.id == first.id
    assert third.page_token == token
    assert third.username == "alice_new"
    assert third.first_name == "Alice New"

    # Passing an unchanged username while changing only first_name works too.
    fourth = await repo.ensure_user(session, 1001, "alice_new", "Alice B")
    assert fourth.first_name == "Alice B"
    assert fourth.username == "alice_new"

    count = await session.scalar(select(func.count()).select_from(User))
    assert count == 1


async def test_ensure_user_tokens_are_unique(session: AsyncSession) -> None:
    u1 = await repo.ensure_user(session, 1001)
    u2 = await repo.ensure_user(session, 1002)
    assert u1.id != u2.id
    assert u1.page_token != u2.page_token


async def test_update_user_profile(session: AsyncSession) -> None:
    user = await repo.ensure_user(session, 1001, "alice", "Alice")
    updated = await repo.update_user_profile(session, user, "alice2", "Alice Two")
    assert updated.username == "alice2"
    assert updated.first_name == "Alice Two"

    # None values leave fields untouched.
    kept = await repo.update_user_profile(session, updated, None, "Alice Three")
    assert kept.username == "alice2"
    assert kept.first_name == "Alice Three"


async def test_get_user_by_telegram_id_and_token(session: AsyncSession) -> None:
    user = await repo.ensure_user(session, 1001, "alice", "Alice")

    by_tg = await repo.get_user_by_telegram_id(session, 1001)
    assert by_tg is not None and by_tg.id == user.id
    assert await repo.get_user_by_telegram_id(session, 999999) is None

    by_token = await repo.get_user_by_token(session, user.page_token)
    assert by_token is not None and by_token.id == user.id
    assert await repo.get_user_by_token(session, "no-such-token") is None


# --- items -----------------------------------------------------------------


async def test_upsert_items_empty_list(session: AsyncSession) -> None:
    user = await make_user(session)
    assert await repo.upsert_items(session, user.id, []) == (0, 0)


async def test_upsert_items_insert_then_update_preserves_enriched_and_replaces_collections(
    session: AsyncSession,
) -> None:
    user = await make_user(session)

    created, updated = await repo.upsert_items(
        session,
        user.id,
        [
            make_item("aaa"),
            make_item("bbb", caption="Other #Food", collections=["Recipes"], hashtags=["#Food"]),
        ],
    )
    assert (created, updated) == (2, 0)

    items = await repo.list_items(session, user.id)
    assert len(items) == 2
    aaa = next(i for i in items if i.shortcode == "aaa")
    assert aaa.url == "https://www.instagram.com/p/aaa/"
    assert aaa.author_username == "alice"
    assert aaa.author_name == "Alice"
    assert aaa.author_url == "https://instagram.com/alice"
    assert aaa.caption == "Hello #Travel"
    assert aaa.saved_at == date(2025, 5, 1)
    assert aaa.collections == ["Trips"]
    assert aaa.hashtags == ["travel"]
    assert aaa.raw["shortcode"] == "aaa"
    assert aaa.raw["saved_at"] == "2025-05-01"
    assert aaa.enriched is None

    # Simulate an enrichment cache stored by another workstream.
    await session.execute(
        update(Item)
        .where(Item.user_id == user.id, Item.shortcode == "aaa")
        .values(enriched={"title": "Cached", "category": "trips"})
    )
    await session.commit()

    # Re-ingest aaa with changed fields and collections, plus a new item ccc.
    created, updated = await repo.upsert_items(
        session,
        user.id,
        [
            make_item(
                "aaa",
                url="https://www.instagram.com/p/aaa-new/",
                author=Author(username="bob", name="Bob", url="https://instagram.com/bob"),
                caption="Changed #NewTag",
                saved_at=date(2025, 6, 2),
                collections=["New Collection"],
                hashtags=["#Fresh"],
            ),
            make_item("ccc"),
        ],
    )
    assert (created, updated) == (1, 1)

    items = await repo.list_items(session, user.id)
    assert {i.shortcode for i in items} == {"aaa", "bbb", "ccc"}
    aaa = next(i for i in items if i.shortcode == "aaa")
    assert aaa.url == "https://www.instagram.com/p/aaa-new/"
    assert aaa.author_username == "bob"
    assert aaa.author_name == "Bob"
    assert aaa.author_url == "https://instagram.com/bob"
    assert aaa.caption == "Changed #NewTag"
    assert aaa.saved_at == date(2025, 6, 2)
    assert aaa.collections == ["New Collection"]
    assert aaa.hashtags == ["fresh", "newtag"]
    assert aaa.raw["shortcode"] == "aaa"
    assert aaa.raw["caption"] == "Changed #NewTag"
    # Enrichment cache survives the upsert.
    assert aaa.enriched == {"title": "Cached", "category": "trips"}


async def test_upsert_items_dedupes_shortcodes_within_one_call(session: AsyncSession) -> None:
    user = await make_user(session)
    created, updated = await repo.upsert_items(
        session,
        user.id,
        [make_item("dup", caption="first"), make_item("dup", caption="second")],
    )
    assert (created, updated) == (1, 0)
    items = await repo.list_items(session, user.id)
    assert len(items) == 1
    assert items[0].caption == "second"


async def test_list_items_ordering_and_user_scoping(session: AsyncSession) -> None:
    user = await make_user(session, 1001)
    other = await make_user(session, 1002)

    await repo.upsert_items(
        session,
        user.id,
        [
            make_item("jan", saved_at=date(2025, 1, 1)),
            make_item("none", saved_at=None),
            make_item("mar-a", saved_at=date(2025, 3, 1)),
            make_item("mar-b", saved_at=date(2025, 3, 1)),
            make_item("old", saved_at=date(2024, 1, 1)),
        ],
    )
    await repo.upsert_items(session, other.id, [make_item("foreign", saved_at=date(2025, 9, 1))])

    items = await repo.list_items(session, user.id)
    assert [i.shortcode for i in items] == ["mar-b", "mar-a", "jan", "old", "none"]
    assert all(i.user_id == user.id for i in items)

    other_items = await repo.list_items(session, other.id)
    assert [i.shortcode for i in other_items] == ["foreign"]


# --- pages -----------------------------------------------------------------


async def test_save_page_version_bump_and_get_page_by_token(session: AsyncSession) -> None:
    user = await make_user(session)
    page = await repo.save_page(session, user.id, {"meta": {"n": 1}}, "<html>1</html>")
    assert page.user_id == user.id
    assert page.version == 1
    assert page.data == {"meta": {"n": 1}}
    assert page.html == "<html>1</html>"
    assert page.updated_at is not None

    page2 = await repo.save_page(session, user.id, {"meta": {"n": 2}}, "<html>2</html>")
    assert page2.version == 2
    assert page2.data == {"meta": {"n": 2}}
    assert page2.html == "<html>2</html>"

    page3 = await repo.save_page(session, user.id, {"meta": {"n": 3}}, "<html>3</html>")
    assert page3.version == 3

    found = await repo.get_page_by_token(session, user.page_token)
    assert found is not None
    found_user, found_page = found
    assert found_user.id == user.id
    assert found_page.user_id == user.id
    assert found_page.version == 3
    assert found_page.data == {"meta": {"n": 3}}
    assert found_page.html == "<html>3</html>"

    assert await repo.get_page_by_token(session, "missing-token") is None


async def test_save_page_is_per_user(session: AsyncSession) -> None:
    u1 = await make_user(session, 1001)
    u2 = await make_user(session, 1002)
    p1 = await repo.save_page(session, u1.id, {"u": 1}, "<html>u1</html>")
    p2 = await repo.save_page(session, u2.id, {"u": 2}, "<html>u2</html>")
    assert p1.version == 1
    assert p2.version == 1
    assert p2.user_id == u2.id


async def test_repair_legacy_seed_page(session: AsyncSession) -> None:
    user = await make_user(session)
    page = await repo.repair_legacy_seed_page(
        session, user.id, "<html>seed</html>", {"meta": {"seed": True}, "items": []}
    )
    assert page.version == 1
    assert page.html == "<html>seed</html>"
    assert page.data == {"meta": {"seed": True}, "items": []}

    found = await repo.get_page_by_token(session, user.page_token)
    assert found is not None
    assert found[1].html == "<html>seed</html>"

    # Calling again on an existing page must not fail; it replaces content.
    replaced = await repo.repair_legacy_seed_page(
        session, user.id, "<html>repaired</html>", {"meta": {"seed": False}, "items": []}
    )
    assert replaced.user_id == user.id
    assert replaced.html == "<html>repaired</html>"
    assert replaced.data == {"meta": {"seed": False}, "items": []}
    assert replaced.version == 2

    count = await session.scalar(select(func.count()).select_from(Page))
    assert count == 1


async def test_repair_legacy_seed_page_replaces_existing_saved_page(session: AsyncSession) -> None:
    user = await make_user(session)
    await repo.save_page(session, user.id, {"old": True}, "<html>old</html>")
    repaired = await repo.repair_legacy_seed_page(session, user.id, "<html>new</html>", {"new": True})
    assert repaired.html == "<html>new</html>"
    assert repaired.data == {"new": True}
    assert repaired.version >= 2


# --- drive sources ---------------------------------------------------------


async def test_drive_source_lifecycle(session: AsyncSession) -> None:
    user = await make_user(session, 1001)
    assert await repo.get_drive_source(session, user.id) is None

    src = await repo.set_drive_source(session, user.id, "https://drive.google.com/file/d/abc/view", "file", "abc")
    assert src.id is not None
    assert src.user_id == user.id
    assert src.url == "https://drive.google.com/file/d/abc/view"
    assert src.kind == "file"
    assert src.file_id == "abc"
    assert src.status == "pending"
    assert src.error is None
    assert src.last_checked_at is None
    assert src.last_synced_at is None
    assert src.last_remote_md5 is None
    assert src.last_remote_modified is None
    assert src.created_at is not None
    assert src.updated_at is not None

    fetched = await repo.get_drive_source(session, user.id)
    assert fetched is not None and fetched.id == src.id

    now = datetime.now(UTC)
    updated = await repo.update_drive_state(
        session,
        src.id,
        status="done",
        error=None,
        last_checked_at=now,
        last_synced_at=now,
        last_remote_md5="deadbeef",
        last_remote_modified="2025-05-01T10:00:00Z",
    )
    assert updated is not None
    assert updated.status == "done"
    assert updated.last_checked_at is not None
    assert updated.last_synced_at is not None
    assert updated.last_remote_md5 == "deadbeef"
    assert updated.last_remote_modified == "2025-05-01T10:00:00Z"
    assert updated.updated_at is not None

    # Replacing the source keeps one row per user and resets state.
    replaced = await repo.set_drive_source(
        session, user.id, "https://drive.google.com/drive/folders/xyz", "folder", None
    )
    assert replaced.id == src.id
    assert replaced.url == "https://drive.google.com/drive/folders/xyz"
    assert replaced.kind == "folder"
    assert replaced.file_id is None
    assert replaced.status == "pending"
    assert replaced.error is None
    assert replaced.last_checked_at is None
    assert replaced.last_synced_at is None
    assert replaced.last_remote_md5 is None
    assert replaced.last_remote_modified is None

    rows = await session.scalar(select(func.count()).select_from(DriveSource))
    assert rows == 1

    assert await repo.delete_drive_source(session, user.id) is True
    assert await repo.get_drive_source(session, user.id) is None
    assert await repo.delete_drive_source(session, user.id) is False


async def test_list_active_drive_sources_excludes_disabled(session: AsyncSession) -> None:
    u1 = await make_user(session, 1001)
    u2 = await make_user(session, 1002)
    u3 = await make_user(session, 1003)
    assert await repo.list_active_drive_sources(session) == []

    s1 = await repo.set_drive_source(session, u1.id, "url1", "file", "f1")
    s2 = await repo.set_drive_source(session, u2.id, "url2", "folder")
    s3 = await repo.set_drive_source(session, u3.id, "url3", "file", "f3")
    await repo.update_drive_state(session, s3.id, status="disabled")

    active = await repo.list_active_drive_sources(session)
    assert {s.id for s in active} == {s1.id, s2.id}
    assert all(s.status != "disabled" for s in active)


async def test_update_drive_state_missing_row_and_invalid_field(session: AsyncSession) -> None:
    user = await make_user(session)
    assert await repo.update_drive_state(session, 999999, status="done") is None

    src = await repo.set_drive_source(session, user.id, "url", "file", "f")
    with pytest.raises(ValueError):
        await repo.update_drive_state(session, src.id, not_a_column="x")
    with pytest.raises(ValueError):
        await repo.update_drive_state(session, src.id, user_id=user.id + 1)


# --- sources ---------------------------------------------------------------


async def test_add_source_and_latest_source(session: AsyncSession) -> None:
    user = await make_user(session, 1001)
    other = await make_user(session, 1002)
    assert await repo.latest_source(session, user.id) is None

    s1 = await repo.add_source(
        session,
        user.id,
        "zip_upload",
        original_name="export.zip",
        size_bytes=12345,
        sha256="a" * 64,
        item_count=7,
    )
    assert s1.id is not None
    assert s1.user_id == user.id
    assert s1.kind == "zip_upload"
    assert s1.status == "done"
    assert s1.original_name == "export.zip"
    assert s1.size_bytes == 12345
    assert s1.sha256 == "a" * 64
    assert s1.source_url is None
    assert s1.error is None
    assert s1.item_count == 7
    assert s1.created_at is not None
    assert s1.processed_at is not None

    s2 = await repo.add_source(
        session,
        user.id,
        "drive_zip",
        source_url="https://drive.google.com/file/d/x/view",
        status="error",
        error="download failed",
        item_count=0,
    )
    assert s2.id > s1.id
    assert s2.status == "error"
    assert s2.error == "download failed"
    assert s2.source_url == "https://drive.google.com/file/d/x/view"

    s3 = await repo.add_source(session, user.id, "drive_zip", status="pending")
    assert s3.status == "pending"
    assert s3.processed_at is None

    latest = await repo.latest_source(session, user.id)
    assert latest is not None and latest.id == s3.id

    # Other users do not leak into the query.
    assert await repo.latest_source(session, other.id) is None
    await repo.add_source(session, other.id, "seed")
    other_latest = await repo.latest_source(session, other.id)
    assert other_latest is not None and other_latest.user_id == other.id


# --- constraints -----------------------------------------------------------


async def test_delete_user_cascades(session: AsyncSession) -> None:
    user = await make_user(session)
    await repo.upsert_items(session, user.id, [make_item("x")])
    await repo.save_page(session, user.id, {"a": 1}, "<html></html>")
    await repo.add_source(session, user.id, "seed")
    await repo.set_drive_source(session, user.id, "url", "file")

    await session.execute(delete(User).where(User.id == user.id))
    await session.commit()

    for model in (Item, Page, Source, DriveSource):
        assert await session.scalar(select(func.count()).select_from(model)) == 0
