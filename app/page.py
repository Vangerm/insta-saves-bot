"""Build the page data + standalone HTML.

Implemented by the parser/page workstream.
"""
from __future__ import annotations

from collections.abc import Mapping

from .schemas import Category, PageData, ParsedItem


def build_page_data(
    items: list[ParsedItem],
    *,
    export_date: str | None = None,
    source_zip: str = "",
    enrichment_items: Mapping[str, dict] | None = None,
    enrichment_categories: list[dict] | None = None,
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

    export_date defaults to latest item saved_at or today (ISO YYYY-MM-DD).
    """
    raise NotImplementedError


def render_page_html(page: PageData) -> str:
    """Inject the page JSON into the template and return standalone HTML.
    Escape `</` in JSON as `<\\/` to keep the inline <script> intact.
    """
    raise NotImplementedError


def page_to_dict(page: PageData) -> dict:
    return page.model_dump(mode="json")
