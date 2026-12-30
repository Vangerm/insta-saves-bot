"""Seed the owner's ready page (data.json + index.html) into the database.

Usage (inside the app container or locally with DATABASE_URL):
    python -m scripts.seed_owner --telegram-id 469873066 --data /seed/data.json --html /seed/index.html
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import update

from app import enrichment, repo
from app.db import dispose_engine, get_session_factory
from app.models import Item
from app.schemas import Author, ParsedItem


def _first(value):
    if isinstance(value, list):
        return str(value[0]) if value else ""
    return str(value or "")


def _to_parsed(item: dict) -> ParsedItem:
    author = item.get("author") or {}
    saved_at = item.get("saved_at") or None
    from datetime import date

    parsed_date = date.fromisoformat(saved_at) if saved_at else None
    return ParsedItem(
        shortcode=item.get("shortcode") or item.get("id"),
        url=item.get("url", ""),
        author=Author(
            username=_first(author.get("username")),
            name=_first(author.get("name")),
            url=_first(author.get("url")),
        ),
        caption=item.get("caption", ""),
        saved_at=parsed_date,
        collections=list(item.get("collections") or []),
        hashtags=[t[0] if isinstance(t, list) and t else str(t) for t in (item.get("hashtags") or [])],
    )


async def seed(telegram_id: int, data_path: Path, html_path: Path) -> None:
    data = json.loads(data_path.read_text(encoding="utf-8"))
    html = html_path.read_text(encoding="utf-8")
    items = data.get("items") or []
    parsed = [_to_parsed(item) for item in items]
    async with get_session_factory()() as session:
        user = await repo.ensure_user(session, telegram_id, "owner", "Owner")
        created, updated = await repo.upsert_items(session, user.id, parsed)
        for item in items:
            shortcode = item.get("shortcode") or item.get("id")
            enriched = {
                key: item[key]
                for key in ("title", "type", "summary", "tags", "highlights", "sections", "links", "category")
                if key in item
            }
            enriched["_v"] = enrichment.PROMPT_VERSION
            enriched["_caption_hash"] = enrichment.caption_hash(item.get("caption", ""))
            await session.execute(
                update(Item)
                .where(Item.user_id == user.id, Item.shortcode == shortcode)
                .values(enriched=enriched)
            )
        await session.commit()
        await repo.repair_legacy_seed_page(session, user.id, html, data)
        await repo.add_source(
            session, user.id, "seed", original_name="index.html", status="done", item_count=len(items)
        )
        print(f"owner telegram_id={user.telegram_id} user_id={user.id} token={user.page_token}")
        print(f"items: {len(items)} (created {created}, updated {updated})")
    await dispose_engine()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--telegram-id", type=int, required=True)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--html", type=Path, required=True)
    args = parser.parse_args()
    asyncio.run(seed(args.telegram_id, args.data, args.html))


if __name__ == "__main__":
    main()
