"""Build the page data + standalone HTML.

Pure transformation from normalized `ParsedItem`s to the exact structure the
existing template (`app/templates/page_template.html`) consumes, plus optional
enrichment overlay and standalone HTML rendering.
"""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Mapping
from datetime import date, datetime
from pathlib import Path
from typing import Any

from .schemas import Author, Category, CollectionMeta, PageData, PageItem, ParsedItem

PLACEHOLDER = "__DATA_JSON__"
UNSORTED_ID = "unsorted"
UNSORTED_NAME = "Без подборки"
ALL_ID = "all"
ALL_NAME = "Все сохранёнки"
NO_CAPTION_SUMMARY = "Без описания — смотрите оригинал"
NO_CAPTION_NOTE = "В выгрузке только ссылка и автор."
DEFAULT_COLLECTION_DESCRIPTION = "Подборка из Instagram"

# (color, soft) — eight tasteful pairs, deterministic pick by name hash.
_PALETTE: tuple[tuple[str, str], ...] = (
    ("#5b5bd6", "#ecebff"),
    ("#c0265e", "#fde8f0"),
    ("#0f766e", "#d9f5f0"),
    ("#b45309", "#fdf0dc"),
    ("#2563eb", "#e3edff"),
    ("#7c3aed", "#f1e8ff"),
    ("#be123c", "#ffe4e9"),
    ("#15803d", "#e2f7e8"),
)

_ICONS: tuple[str, ...] = (
    "📌",
    "✨",
    "🔥",
    "💡",
    "🎯",
    "🧠",
    "🌿",
    "🍳",
    "💪",
    "✈️",
    "🎨",
    "📚",
    "🎬",
    "🛍️",
    "💻",
    "🧘",
)

_MONTHS_GENITIVE: tuple[str, ...] = (
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
)

_CYRILLIC: dict[str, str] = {
    "а": "a",
    "б": "b",
    "в": "v",
    "г": "g",
    "д": "d",
    "е": "e",
    "ё": "e",
    "ж": "zh",
    "з": "z",
    "и": "i",
    "й": "y",
    "к": "k",
    "л": "l",
    "м": "m",
    "н": "n",
    "о": "o",
    "п": "p",
    "р": "r",
    "с": "s",
    "т": "t",
    "у": "u",
    "ф": "f",
    "х": "kh",
    "ц": "ts",
    "ч": "ch",
    "ш": "sh",
    "щ": "shch",
    "ъ": "",
    "ы": "y",
    "ь": "",
    "э": "e",
    "ю": "yu",
    "я": "ya",
    "і": "i",
    "ї": "yi",
    "є": "ye",
    "ґ": "g",
}


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #


def _digest(name: str) -> int:
    return int.from_bytes(hashlib.sha1(name.encode("utf-8")).digest()[:8], "big")


def _icon_for(name: str) -> str:
    return _ICONS[_digest(name) % len(_ICONS)]


def _colors_for(name: str) -> tuple[str, str]:
    return _PALETTE[_digest(name) % len(_PALETTE)]


def slugify(text: str) -> str:
    """ASCII-safe transliterated slug, unique suffix handled by caller."""
    out: list[str] = []
    for ch in str(text).lower():
        if ch in _CYRILLIC:
            out.append(_CYRILLIC[ch])
        elif ch.isascii() and ch.isalnum():
            out.append(ch)
        else:
            decomposed = unicodedata.normalize("NFKD", ch).encode("ascii", "ignore").decode("ascii")
            if decomposed and decomposed.isalnum():
                out.append(decomposed.lower())
            else:
                out.append("-")
    slug = re.sub(r"-+", "-", "".join(out)).strip("-")
    return slug or "collection"


def _unique_slug(base: str, used: set[str]) -> str:
    candidate = base
    counter = 2
    while candidate in used:
        candidate = f"{base}-{counter}"
        counter += 1
    used.add(candidate)
    return candidate


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _collapse(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _first_line_title(caption: str, limit: int = 70) -> str:
    for line in (caption or "").splitlines():
        cleaned = _collapse(line)
        if cleaned:
            return _truncate(cleaned, limit)
    return ""


def _short_summary(caption: str, limit: int = 200) -> str:
    collapsed = _collapse(caption)
    if not collapsed:
        return NO_CAPTION_SUMMARY
    return _truncate(collapsed, limit)


def _as_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return date.fromisoformat(value.strip()[:10])
        except ValueError:
            return None
    return None


def _iso_date(value: Any) -> str:
    if value is None:
        return ""
    parsed = _as_date(value)
    if parsed is not None:
        return parsed.isoformat()
    if isinstance(value, str):
        return value.strip()
    return ""


def format_date_human(iso_date: str) -> str:
    parsed = _as_date(iso_date)
    if parsed is None:
        return ""
    return f"{parsed.day} {_MONTHS_GENITIVE[parsed.month - 1]} {parsed.year}"


def _dedupe_items(items: list[ParsedItem]) -> list[ParsedItem]:
    result: list[ParsedItem] = []
    by_code: dict[str, ParsedItem] = {}
    for item in items:
        key = item.shortcode or item.url
        if not key:
            continue
        if key in by_code:
            existing = by_code[key]
            for collection in item.collections:
                name = (collection or "").strip()
                if name and name not in existing.collections:
                    existing.collections.append(name)
            if not existing.caption and item.caption:
                existing.caption = item.caption
            if existing.saved_at is None and item.saved_at is not None:
                existing.saved_at = item.saved_at
            if not existing.author.username and item.author.username:
                existing.author = item.author.model_copy(deep=True)
            continue
        copy = item.model_copy(deep=True)
        copy.collections = [c.strip() for c in copy.collections if (c or "").strip()]
        by_code[key] = copy
        result.append(copy)
    return result


def _json_safe(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False, default=str))


def _normalize_enrichment_categories(raw: list[dict] | list[Any]) -> list[Category]:
    categories: list[Category] = []
    seen: set[str] = set()
    for entry in raw:
        if not isinstance(entry, Mapping):
            continue
        data = dict(entry)
        cid = str(data.get("id") or "").strip()
        name = str(data.get("name") or "").strip()
        if not cid and name:
            cid = slugify(name)
        if not cid:
            continue
        if cid in seen:
            continue
        seen.add(cid)
        color = str(data.get("color") or _PALETTE[0][0])
        soft = str(data.get("soft") or _PALETTE[0][1])
        categories.append(
            Category(
                id=cid,
                name=name or cid,
                icon=str(data.get("icon") or "📌"),
                color=color,
                soft=soft,
                description=str(data.get("description") or ""),
            )
        )
    return categories


def _collection_meta_defaults(name: str, count: int) -> CollectionMeta:
    return CollectionMeta(
        name=name,
        count=count,
        icon=_icon_for(name),
        description=DEFAULT_COLLECTION_DESCRIPTION,
    )


def _apply_collections_meta(
    collection_names: list[str],
    items: list[ParsedItem],
    collections_meta: Mapping[str, dict] | list[dict] | None,
) -> list[CollectionMeta]:
    """Build PageData.collections.

    Prior metadata (``{"name": ..., "icon": ..., "description": ...}`` entries)
    wins for matching names; its order is preserved and any new collection is
    appended in first-appearance order. Counts are always recomputed from items.
    """
    counts: dict[str, int] = {name: 0 for name in collection_names}
    for item in items:
        for collection in item.collections:
            name = (collection or "").strip()
            if not name:
                continue
            counts[name] = counts.get(name, 0) + 1

    prior: list[tuple[str, dict]] = []
    if isinstance(collections_meta, Mapping):
        for key, value in collections_meta.items():
            if not isinstance(value, Mapping):
                continue
            entry = dict(value)
            entry.setdefault("name", str(key))
            prior.append((str(entry.get("name") or key), entry))
    elif isinstance(collections_meta, (list, tuple)):
        for value in collections_meta:
            if not isinstance(value, Mapping):
                continue
            entry = dict(value)
            name = str(entry.get("name") or "").strip()
            if name:
                prior.append((name, entry))

    ordered: list[str] = []
    seen: set[str] = set()
    for name, _entry in prior:
        if name in counts and name not in seen:
            seen.add(name)
            ordered.append(name)
    for name in counts:
        if name not in seen:
            seen.add(name)
            ordered.append(name)

    prior_by_name = {name: entry for name, entry in prior if name in counts}
    result: list[CollectionMeta] = []
    for name in ordered:
        meta = _collection_meta_defaults(name, counts.get(name, 0))
        entry = prior_by_name.get(name)
        if entry:
            icon = entry.get("icon")
            description = entry.get("description")
            if icon is not None and str(icon).strip():
                meta.icon = str(icon)
            if description is not None and str(description).strip():
                meta.description = str(description)
        result.append(meta)
    return result


# --------------------------------------------------------------------------- #
# public API
# --------------------------------------------------------------------------- #


def build_page_data(
    items: list[ParsedItem],
    *,
    export_date: str | None = None,
    source_zip: str = "",
    enrichment_items: Mapping[str, dict] | None = None,
    enrichment_categories: list[dict] | None = None,
    collections_meta: Mapping[str, dict] | list[dict] | None = None,
) -> PageData:
    """Turn normalized items into the exact `{meta, categories, collections, items}`
    structure the existing page template consumes (`app/templates/page_template.html`).

    Mechanical mode (no enrichment):
    - categories derived from Instagram collections ("Без подборки" for the rest),
      stable slug ids, deterministic colors/icons;
    - title = first non-empty caption line (or @author / «Сохранёнка»), truncated;
    - summary = caption trimmed; sections: caption text + note; links: []
    - tags = hashtags; highlights = up to 3 hashtags/keywords.
    With enrichment_items (shortcode -> {title, type, summary, tags, highlights,
    sections, links, category}) those fields override mechanical ones, and
    enrichment_categories (list of {id,name,icon,color,soft,description}) replaces
    derived categories. Items whose category is unknown fall back safely.
    ``collections_meta`` carries prior `collections` metadata (list of dicts or a
    name -> dict mapping): matching names keep icon/description, prior order is
    preserved and counts are recomputed; new collections get deterministic defaults.

    export_date defaults to latest item saved_at or today (ISO YYYY-MM-DD).
    """
    clean_items = _dedupe_items(items or [])

    collection_names: list[str] = []
    for item in clean_items:
        for collection in item.collections:
            name = (collection or "").strip()
            if name and name not in collection_names:
                collection_names.append(name)

    has_collections = bool(collection_names)
    categories: list[Category] = []
    slug_map: dict[str, str] = {}
    has_unsorted = False

    if has_collections:
        used = {UNSORTED_ID, ALL_ID}
        for name in collection_names:
            slug = _unique_slug(slugify(name), used)
            slug_map[name] = slug
            color, soft = _colors_for(name)
            categories.append(
                Category(
                    id=slug,
                    name=name,
                    icon=_icon_for(name),
                    color=color,
                    soft=soft,
                    description=DEFAULT_COLLECTION_DESCRIPTION,
                )
            )
        has_unsorted = any(not item.collections for item in clean_items)
        if has_unsorted:
            categories.append(
                Category(
                    id=UNSORTED_ID,
                    name=UNSORTED_NAME,
                    icon="📥",
                    color="#64748b",
                    soft="#eef2f6",
                    description="Сохранёнки без исходной подборки",
                )
            )
    else:
        color, soft = _PALETTE[0]
        categories.append(
            Category(
                id=ALL_ID,
                name=ALL_NAME,
                icon="🗂️",
                color=color,
                soft=soft,
                description="Все сохранённые публикации из выгрузки",
            )
        )

    page_items: list[PageItem] = []
    for item in clean_items:
        caption = (item.caption or "").strip()
        author = Author(
            username=(item.author.username or "").strip(),
            name=(item.author.name or "").strip(),
            url=(item.author.url or "").strip(),
        )
        hashtags = item.normalized_hashtags()
        tags = hashtags[:6]
        highlights = [f"#{tag}" for tag in tags[:3]]
        title = _first_line_title(caption) or (
            f"@{author.username}" if author.username else "Сохранёнка"
        )
        summary = _short_summary(caption)
        if caption:
            sections = [{"kind": "text", "title": "Описание", "text": caption}]
        else:
            sections = [{"kind": "note", "title": "Без описания", "text": NO_CAPTION_NOTE}]

        if item.collections:
            first_collection = item.collections[0].strip()
            category = slug_map.get(first_collection, UNSORTED_ID if has_unsorted else ALL_ID)
        else:
            category = UNSORTED_ID if has_unsorted else ALL_ID

        saved_at = _iso_date(item.saved_at)
        page_items.append(
            PageItem(
                id=item.shortcode or item.url,
                title=title,
                type="Reel" if "/reel/" in item.url else "Пост",
                category=category,
                summary=summary,
                tags=tags,
                highlights=highlights,
                sections=sections,
                links=[],
                url=item.url,
                shortcode=item.shortcode,
                saved_at=saved_at,
                author=author,
                collections=list(item.collections),
                hashtags=[[tag] for tag in hashtags],
                caption=caption,
            )
        )

    # Enrichment categories replace derived ones when provided (non-empty).
    if enrichment_categories:
        replaced = _normalize_enrichment_categories(enrichment_categories)
        if replaced:
            categories = replaced

    category_ids = {category.id for category in categories}
    fallback_category = (
        UNSORTED_ID
        if UNSORTED_ID in category_ids
        else (ALL_ID if ALL_ID in category_ids else categories[0].id)
    )

    enrichment = enrichment_items if isinstance(enrichment_items, Mapping) else {}
    for page_item in page_items:
        override = enrichment.get(page_item.shortcode)
        if override is None:
            override = enrichment.get(page_item.id)
        if isinstance(override, Mapping):
            for field in ("title", "type", "summary", "category"):
                value = override.get(field)
                if value is None:
                    continue
                text = str(value).strip()
                if text:
                    setattr(page_item, field, text)
            for field in ("tags", "highlights"):
                value = override.get(field)
                if value is None:
                    continue
                raw_list = [value] if isinstance(value, str) else value
                if not isinstance(raw_list, (list, tuple)):
                    continue
                cleaned: list[str] = []
                for entry in raw_list:
                    if entry is None:
                        continue
                    text = str(entry).strip()
                    if field == "tags":
                        text = text.lstrip("#").strip()
                    if text:
                        cleaned.append(text)
                setattr(page_item, field, cleaned)
            for field in ("sections", "links"):
                value = override.get(field)
                if value is None:
                    continue
                if not isinstance(value, (list, tuple)):
                    continue
                cleaned_dicts = [
                    _json_safe(dict(entry)) for entry in value if isinstance(entry, Mapping)
                ]
                setattr(page_item, field, cleaned_dicts)

        if page_item.category not in category_ids:
            page_item.category = fallback_category

    # Date: explicit > latest item saved_at > today.
    if export_date is not None and str(export_date).strip():
        export_iso = _iso_date(export_date)
    else:
        saved_dates = [d for d in (_as_date(item.saved_at) for item in clean_items) if d]
        export_iso = max(saved_dates).isoformat() if saved_dates else date.today().isoformat()

    export_human = format_date_human(export_iso) or export_iso
    meta = {
        "export_date": export_iso,
        "export_date_human": export_human,
        "total": len(page_items),
        "source_zip": source_zip or "",
        "note": "",
    }

    page_collections = _apply_collections_meta(collection_names, clean_items, collections_meta)
    return PageData(
        meta=meta,
        categories=categories,
        collections=page_collections,
        items=page_items,
    )


def page_to_dict(page: PageData) -> dict:
    return page.model_dump(mode="json")


def _template_file() -> Path:
    try:
        from .config import get_settings

        path = Path(get_settings().template_path)
        if path.is_file():
            return path
    except Exception:  # noqa: BLE001 - fall through to the bundled template
        pass
    return Path(__file__).resolve().parent / "templates" / "page_template.html"


def render_page_html(page: PageData) -> str:
    """Inject the page JSON into the template and return standalone HTML.
    Escape `</` in JSON as `<\\/` to keep the inline <script> intact.
    """
    template_path = _template_file()
    try:
        template = template_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise RuntimeError(f"Unable to read page template {template_path}: {exc}") from exc

    if PLACEHOLDER not in template:
        raise ValueError(
            f"Page template {template_path} is missing the {PLACEHOLDER} placeholder"
        )

    payload = json.dumps(page_to_dict(page), ensure_ascii=False)
    payload = (
        payload.replace("</", "<\\/")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )
    return template.replace(PLACEHOLDER, payload, 1)
