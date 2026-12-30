"""Optional LLM enrichment of saved posts (OpenAI-compatible API).

Enabled only when LLM_API_KEY and LLM_MODEL are set. Results are cached per item
in `items.enriched` (keyed by caption hash) so rebuilds don't re-call the model.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from typing import Any

import httpx

from .config import Settings, get_settings
from .models import Item

log = logging.getLogger(__name__)

PROMPT_VERSION = 1
MAX_CAPTION_CHARS = 4000

SYSTEM_PROMPT = """Ты — редактор личной библиотеки сохранёнок из Instagram.
По описанию публикации (caption), автору и подборкам составь карточку на русском.
Верни СТРОГО один JSON-объект без markdown и пояснений:
{
  "title": "короткий ёмкий заголовок до 70 символов",
  "type": "тип: Рецепт / Тренировка / Подборка / Видео / Обзор / Статья / Игра / Товар / Лайфхак / Другое",
  "summary": "суть в 1-2 предложениях, до 200 символов",
  "tags": ["до 5 коротких тегов"],
  "highlights": ["до 3 ключевых факта/цифры из текста"],
  "sections": [
    // допустимые kind:
    // {"kind":"text","title":"...","text":"..."}
    // {"kind":"list","title":"...","items":["..."]}
    // {"kind":"steps","title":"...","items":["..."]}
    // {"kind":"ingredients","title":"...","groups":[{"name":"...","items":["..."]}]}
    // {"kind":"proscons","title":"...","blocks":[{"name":"...","pros":["..."],"cons":["..."]}]}
    // {"kind":"note","title":"...","text":"..."}
  ],
  "links": [{"label": "...", "url": "https://..."}]
}
Правила: не выдумывай факты, которых нет в описании; если в описании только анонс —
так и напиши в note-секции. Ссылки добавляй только те, что явно есть в тексте.
Пиши по-русски, даже если описание на другом языке."""


def is_enabled(settings: Settings | None = None) -> bool:
    settings = settings or get_settings()
    return bool(settings.llm_api_key and settings.llm_model and settings.llm_base_url)


def caption_hash(caption: str) -> str:
    return hashlib.sha256((caption or "").encode("utf-8")).hexdigest()[:16]


def cache_valid(item: Item) -> bool:
    enriched = item.enriched or {}
    return (
        bool(enriched.get("title"))
        and enriched.get("_v") == PROMPT_VERSION
        and enriched.get("_caption_hash") == caption_hash(item.caption)
    )


def build_user_prompt(item: Item) -> str:
    author = item.author_name or item.author_username or "не указан"
    collections = ", ".join(item.collections or []) or "нет"
    caption = (item.caption or "").strip()[:MAX_CAPTION_CHARS]
    return (
        f"URL: {item.url}\n"
        f"Автор: {author} (@{item.author_username or 'unknown'})\n"
        f"Подборки Instagram: {collections}\n"
        f"Дата сохранения: {item.saved_at or 'неизвестна'}\n"
        f"Описание:\n{caption or '(пусто)'}"
    )


def _parse_json(content: str) -> dict[str, Any] | None:
    text = (content or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
        text = text.strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            data = json.loads(text[start : end + 1])
        except json.JSONDecodeError:
            return None
    return data if isinstance(data, dict) else None


def _clean_str_list(value: Any, limit: int = 8) -> list[str]:
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for entry in value:
        if isinstance(entry, (str, int, float)):
            text = str(entry).strip()
            if text:
                out.append(text[:300])
        if len(out) >= limit:
            break
    return out


_ALLOWED_KINDS = {"text", "list", "steps", "ingredients", "proscons", "note"}


def _clean_sections(value: Any) -> list[dict]:
    if not isinstance(value, list):
        return []
    sections: list[dict] = []
    for raw in value[:8]:
        if not isinstance(raw, dict):
            continue
        kind = raw.get("kind")
        if kind not in _ALLOWED_KINDS:
            continue
        section: dict[str, Any] = {"kind": kind}
        if isinstance(raw.get("title"), str) and raw["title"].strip():
            section["title"] = raw["title"].strip()[:200]
        if kind in {"text", "note"}:
            text = str(raw.get("text") or "").strip()
            if text:
                section["text"] = text[:4000]
            else:
                continue
        elif kind in {"list", "steps"}:
            items = _clean_str_list(raw.get("items"), limit=30)
            if items:
                section["items"] = items
            else:
                continue
        elif kind == "ingredients":
            groups = []
            for group in (raw.get("groups") or [])[:10]:
                if isinstance(group, dict):
                    g_items = _clean_str_list(group.get("items"), limit=40)
                    if g_items:
                        groups.append({"name": str(group.get("name") or "").strip()[:100], "items": g_items})
            if groups:
                section["groups"] = groups
            else:
                continue
        elif kind == "proscons":
            blocks = []
            for block in (raw.get("blocks") or [])[:6]:
                if isinstance(block, dict):
                    pros = _clean_str_list(block.get("pros"), limit=15)
                    cons = _clean_str_list(block.get("cons"), limit=15)
                    if pros or cons:
                        blocks.append(
                            {"name": str(block.get("name") or "").strip()[:100], "pros": pros, "cons": cons}
                        )
            if blocks:
                section["blocks"] = blocks
            else:
                continue
        sections.append(section)
    return sections


def sanitize_enrichment(raw: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if isinstance(raw.get("title"), str) and raw["title"].strip():
        out["title"] = raw["title"].strip()[:200]
    if isinstance(raw.get("type"), str) and raw["type"].strip():
        out["type"] = raw["type"].strip()[:80]
    if isinstance(raw.get("summary"), str) and raw["summary"].strip():
        out["summary"] = raw["summary"].strip()[:600]
    tags = _clean_str_list(raw.get("tags"), limit=6)
    if tags:
        out["tags"] = tags
    highlights = _clean_str_list(raw.get("highlights"), limit=3)
    if highlights:
        out["highlights"] = highlights
    sections = _clean_sections(raw.get("sections"))
    if sections:
        out["sections"] = sections
    links = []
    for link in (raw.get("links") or [])[:6]:
        if isinstance(link, dict):
            url = str(link.get("url") or "").strip()
            if url.startswith(("http://", "https://")):
                links.append({"label": str(link.get("label") or "Ссылка").strip()[:120], "url": url[:1000]})
    if links:
        out["links"] = links
    if isinstance(raw.get("category"), str) and raw["category"].strip():
        out["category"] = raw["category"].strip()[:64]
    return out


async def _call_llm(item: Item, settings: Settings, client: httpx.AsyncClient) -> dict[str, Any] | None:
    payload = {
        "model": settings.llm_model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": build_user_prompt(item)},
        ],
        "temperature": 0.2,
    }
    headers = {"Authorization": f"Bearer {settings.llm_api_key}", "Content-Type": "application/json"}
    url = settings.llm_base_url.rstrip("/") + "/chat/completions"
    response = await client.post(url, json=payload, headers=headers, timeout=90)
    response.raise_for_status()
    data = response.json()
    content = data["choices"][0]["message"]["content"]
    parsed = _parse_json(content)
    return sanitize_enrichment(parsed) if parsed else None


async def enrich_items(session, items: list[Item], settings: Settings | None = None) -> dict[str, dict]:
    """Enrich items that have no valid cache. Updates item.enriched in place and
    commits. Returns {shortcode: enrichment} for all items (cached or fresh)."""
    settings = settings or get_settings()
    result: dict[str, dict] = {}
    pending: list[Item] = []
    for item in items:
        if item.enriched and cache_valid(item):
            result[item.shortcode] = item.enriched
        elif (item.caption or "").strip():
            pending.append(item)
        # no caption -> nothing to enrich, mechanical fallback

    if not pending or not is_enabled(settings):
        return result

    semaphore = asyncio.Semaphore(3)
    async with httpx.AsyncClient() as client:
        async def work(item: Item) -> None:
            async with semaphore:
                try:
                    enriched = await _call_llm(item, settings, client)
                except Exception as exc:  # noqa: BLE001
                    log.warning("LLM enrichment failed for %s: %s", item.shortcode, exc)
                    return
                if not enriched:
                    return
                enriched["_v"] = PROMPT_VERSION
                enriched["_caption_hash"] = caption_hash(item.caption)
                item.enriched = enriched
                result[item.shortcode] = enriched

        await asyncio.gather(*(work(item) for item in pending))

    if result:
        await session.commit()
    return result
