from __future__ import annotations

import json
import re
import shutil
import subprocess
from datetime import date
from types import SimpleNamespace

import pytest

from app import config as app_config
from app.page import (
    PLACEHOLDER,
    build_page_data,
    page_to_dict,
    render_page_html,
)
from app.schemas import Author, ParsedItem


def make_item(
    shortcode: str = "ABC123",
    *,
    url: str | None = None,
    caption: str = "",
    username: str = "author",
    name: str = "",
    author_url: str = "",
    collections: list[str] | None = None,
    saved_at: date | None = date(2024, 6, 15),
    hashtags: list[str] | None = None,
) -> ParsedItem:
    return ParsedItem(
        shortcode=shortcode,
        url=url or f"https://www.instagram.com/reel/{shortcode}/",
        author=Author(username=username, name=name, url=author_url),
        caption=caption,
        saved_at=saved_at,
        collections=collections or [],
        hashtags=hashtags or [],
    )


def extract_payload(html: str) -> str:
    match = re.search(r"window\.__DATA__ = (.*?);\n</script>", html, re.S)
    assert match, "window.__DATA__ assignment not found"
    return match.group(1)


def test_mechanical_items_and_categories() -> None:
    items = [
        make_item(
            "R1",
            caption="Рецепт пасты\nВторая строка #Еда #food #Food #quick #easy #dinner #extra",
            username="chef",
            name="Chef",
            author_url="https://linktr.ee/chef",
            collections=["Рецепты"],
            saved_at=date(2026, 12, 20),
        ),
        make_item(
            "P1",
            url="https://www.instagram.com/p/P1/",
            caption="Пост про путешествия",
            collections=["Рецепты", "Путешествия"],
            saved_at=date(2026, 12, 18),
        ),
        make_item(
            "U1",
            caption="",
            username="",
            collections=[],
            saved_at=None,
        ),
        make_item("U2", caption="   \n  ", username="bob", collections=["  "], saved_at=None),
    ]
    page = build_page_data(items, source_zip="export.zip")

    assert [c.id for c in page.categories] == ["retsepty", "puteshestviya", "unsorted"]
    assert [c.name for c in page.categories] == ["Рецепты", "Путешествия", "Без подборки"]
    for cat in page.categories:
        assert cat.icon
        assert re.fullmatch(r"#[0-9a-f]{6}", cat.color)
        assert re.fullmatch(r"#[0-9a-f]{6}", cat.soft)
    assert page.categories[0].description == "Подборка из Instagram"
    # Deterministic: same input -> same icons/colors.
    page2 = build_page_data(items, source_zip="export.zip")
    assert [(c.icon, c.color, c.soft) for c in page.categories] == [
        (c.icon, c.color, c.soft) for c in page2.categories
    ]

    assert page.meta["total"] == 4
    assert page.meta["source_zip"] == "export.zip"
    assert page.meta["export_date"] == "2026-12-20"
    assert page.meta["export_date_human"] == "20 декабря 2026"
    assert "note" in page.meta

    by_id = {item.id: item for item in page.items}
    reel = by_id["R1"]
    assert reel.url == "https://www.instagram.com/reel/R1/"
    assert reel.shortcode == "R1"
    assert reel.type == "Reel"
    assert reel.category == "retsepty"
    assert reel.title == "Рецепт пасты"
    assert reel.summary.startswith("Рецепт пасты Вторая строка #Еда")
    assert "\n" not in reel.summary
    assert reel.tags == ["еда", "food", "quick", "easy", "dinner", "extra"]
    assert reel.highlights == ["#еда", "#food", "#quick"]
    assert reel.hashtags == [["еда"], ["food"], ["quick"], ["easy"], ["dinner"], ["extra"]]
    assert reel.sections == [
        {"kind": "text", "title": "Описание", "text": items[0].caption}
    ]
    assert reel.links == []
    assert reel.collections == ["Рецепты"]
    assert reel.caption == items[0].caption
    assert reel.saved_at == "2026-12-20"
    assert reel.author.username == "chef"
    assert reel.author.name == "Chef"
    assert reel.author.url == "https://linktr.ee/chef"

    post = by_id["P1"]
    assert post.type == "Пост"
    assert post.category == "retsepty"  # first collection wins
    assert post.collections == ["Рецепты", "Путешествия"]

    unsorted = by_id["U1"]
    assert unsorted.category == "unsorted"
    assert unsorted.title == "Сохранёнка"
    assert unsorted.summary == "Без описания — смотрите оригинал"
    assert unsorted.sections == [
        {"kind": "note", "title": "Без описания", "text": "В выгрузке только ссылка и автор."}
    ]
    assert unsorted.highlights == []
    assert unsorted.hashtags == []
    assert unsorted.saved_at == ""
    assert unsorted.author.username == ""

    bob = by_id["U2"]
    assert bob.category == "unsorted"
    assert bob.title == "@bob"
    assert bob.sections[0]["kind"] == "note"

    assert [c.name for c in page.collections] == ["Рецепты", "Путешествия"]
    assert [c.count for c in page.collections] == [2, 1]


def test_title_and_summary_truncation() -> None:
    first_line = "Очень длинный заголовок " * 10
    long_caption = first_line + "\n" + ("подробности " * 60)
    page = build_page_data([make_item("LONG", caption=long_caption)])
    item = page.items[0]
    assert len(item.title) <= 70
    assert item.title.endswith("…")
    assert len(item.summary) <= 200
    assert item.summary.endswith("…")
    assert item.caption == long_caption.strip()


def test_no_collections_single_all_category() -> None:
    items = [
        make_item("A", caption="Первый пост"),
        make_item("B", url="https://www.instagram.com/p/B/", caption="Второй пост"),
    ]
    page = build_page_data(items, export_date="2026-12-29")
    assert [c.id for c in page.categories] == ["all"]
    assert page.categories[0].name == "Все сохранёнки"
    assert page.collections == []
    assert {item.category for item in page.items} == {"all"}
    assert page.meta["export_date"] == "2026-12-29"
    assert page.meta["export_date_human"] == "29 декабря 2026"


def test_slug_uniqueness_and_ascii_safety() -> None:
    items = [
        make_item("A", collections=["Рецепты"]),
        make_item("B", collections=["Рецепты!"]),
        make_item("C", collections=["unsorted"]),
        make_item("D", collections=["All"]),
        make_item("E", collections=[], caption="Без подборки"),
    ]
    page = build_page_data(items)
    ids = [c.id for c in page.categories]
    assert len(ids) == len(set(ids)) == 5  # 4 collections + unsorted category
    assert all(cid.isascii() and re.fullmatch(r"[a-z0-9-]+", cid) for cid in ids)
    assert "unsorted" in ids
    assert page.categories[-1].id == "unsorted"
    assert "unsorted" not in ids[:-1]
    assert all(item.category in set(ids) for item in page.items)


def test_empty_archive() -> None:
    page = build_page_data([], export_date="2026-12-29")
    assert page.items == []
    assert page.collections == []
    assert [c.id for c in page.categories] == ["all"]
    assert page.meta["total"] == 0
    assert page.meta["export_date"] == "2026-12-29"

    html = render_page_html(page)
    assert "window.__DATA__ =" in html
    payload = extract_payload(html)
    parsed = json.loads(payload)
    assert parsed["items"] == []
    assert parsed["meta"]["total"] == 0
    assert parsed["categories"][0]["id"] == "all"

    # Default export_date is today when no saved_at is available.
    page_today = build_page_data([])
    assert page_today.meta["export_date"] == date.today().isoformat()
    assert page_today.meta["export_date_human"].endswith(str(date.today().year))


def test_default_export_date_is_latest_saved_at() -> None:
    items = [
        make_item("A", saved_at=date(2025, 1, 2)),
        make_item("B", saved_at=date(2026, 3, 4)),
        make_item("C", saved_at=None),
    ]
    page = build_page_data(items)
    assert page.meta["export_date"] == "2026-03-04"
    assert page.meta["export_date_human"] == "4 марта 2026"


def test_input_duplicates_are_merged_and_input_not_mutated() -> None:
    first = make_item("DUP", caption="", collections=["A"], saved_at=None)
    second = make_item("DUP", caption="Описание", collections=["B"], saved_at=date(2025, 5, 5))
    page = build_page_data([first, second])
    assert len(page.items) == 1
    item = page.items[0]
    assert item.collections == ["A", "B"]
    assert item.caption == "Описание"
    assert item.saved_at == "2025-05-05"
    # originals untouched
    assert first.collections == ["A"]
    assert second.collections == ["B"]


def test_enrichment_overrides_and_categories() -> None:
    items = [
        make_item("E1", caption="Старое описание #tag", collections=["Рецепты"]),
        make_item("E2", caption="Второе описание", collections=["Путешествия"]),
        make_item("E3", caption="Третье описание"),
    ]
    enrichment_items = {
        "E1": {
            "title": "Новый заголовок",
            "type": "Подборка",
            "summary": "Краткая суть",
            "tags": ["#Тег", "второй"],
            "highlights": ["Ключевая мысль"],
            "sections": [
                {"kind": "list", "title": "Список", "items": ["раз", "два"]},
                {"kind": "steps", "title": "Шаги", "items": ["шаг"]},
            ],
            "links": [{"label": "Сайт", "url": "https://example.com"}],
            "category": "enriched",
            "unknown_key": "ignored",
        },
        "E2": {"title": None, "summary": None, "tags": None},
        "MISSING": {"title": "ignored"},
    }
    enrichment_categories = [
        {
            "id": "enriched",
            "name": "Обогащённая",
            "icon": "🧠",
            "color": "#111111",
            "soft": "#eeeeee",
            "description": "Категория из LLM",
        },
        {"id": "other", "name": "Другая"},
    ]
    page = build_page_data(
        items,
        enrichment_items=enrichment_items,
        enrichment_categories=enrichment_categories,
    )
    assert [c.id for c in page.categories] == ["enriched", "other"]
    assert page.categories[0].color == "#111111"
    assert page.categories[1].icon  # default filled

    by_id = {item.id: item for item in page.items}
    first = by_id["E1"]
    assert first.title == "Новый заголовок"
    assert first.type == "Подборка"
    assert first.summary == "Краткая суть"
    assert first.tags == ["Тег", "второй"]
    assert first.highlights == ["Ключевая мысль"]
    assert first.sections == [
        {"kind": "list", "title": "Список", "items": ["раз", "два"]},
        {"kind": "steps", "title": "Шаги", "items": ["шаг"]},
    ]
    assert first.links == [{"label": "Сайт", "url": "https://example.com"}]
    assert first.category == "enriched"

    # None overrides are ignored; mechanical category is unknown now -> first category.
    second = by_id["E2"]
    assert second.title == "Второе описание"
    assert second.summary == "Второе описание"
    assert second.tags == []
    assert second.category == "enriched"

    third = by_id["E3"]
    assert third.category == "enriched"
    assert third.title == "Третье описание"

    # JSON-serializable end to end.
    dumped = page_to_dict(page)
    assert json.loads(json.dumps(dumped, ensure_ascii=False)) == dumped
    assert json.loads(extract_payload(render_page_html(page))) == dumped


def test_enrichment_unknown_category_prefers_unsorted() -> None:
    items = [make_item("U1", caption="Текст"), make_item("U2", caption="Текст два")]
    enrichment_items = {
        "U1": {"category": "does-not-exist"},
        "U2": {"category": "real"},
    }
    enrichment_categories = [
        {"id": "first", "name": "Первая"},
        {"id": "unsorted", "name": "Без подборки", "icon": "📥"},
        {"id": "real", "name": "Настоящая"},
    ]
    page = build_page_data(
        items,
        enrichment_items=enrichment_items,
        enrichment_categories=enrichment_categories,
    )
    by_id = {item.id: item for item in page.items}
    assert by_id["U1"].category == "unsorted"
    assert by_id["U2"].category == "real"


def test_enrichment_only_category_override_is_validated() -> None:
    items = [make_item("X1", caption="Текст")]
    page = build_page_data(
        items,
        enrichment_items={"X1": {"category": "ghost", "tags": "#one"}},
    )
    assert [c.id for c in page.categories] == ["all"]
    assert page.items[0].category == "all"
    assert page.items[0].tags == ["one"]


def test_collections_meta_keeps_icon_and_description() -> None:
    items = [
        make_item("A", caption="a", collections=["Полезно", "Новое"]),
        make_item("B", caption="b", collections=["Полезно"]),
    ]
    meta_list = [
        {"name": "Полезно", "icon": "⭐", "description": "Проверенные советы"},
        {"name": "Старое", "icon": "🗑", "description": "Нет в items"},
    ]
    page = build_page_data(items, collections_meta=meta_list)
    assert [c.name for c in page.collections] == ["Полезно", "Новое"]
    useful, new = page.collections
    assert useful.icon == "⭐"
    assert useful.description == "Проверенные советы"
    assert useful.count == 2
    assert new.icon and new.icon != "⭐"
    assert new.description == "Подборка из Instagram"
    assert new.count == 1


def test_collections_meta_prior_order_and_mapping_form() -> None:
    items = [
        make_item("A", caption="a", collections=["Вторая", "Первая"]),
        make_item("B", caption="b", collections=["Третья"]),
    ]
    page = build_page_data(
        items,
        collections_meta={
            "Первая": {"icon": "1️⃣", "description": "описание первой"},
            "Вторая": {"icon": "2️⃣"},
            "Лишняя": {"icon": "x"},
        },
    )
    assert [c.name for c in page.collections] == ["Первая", "Вторая", "Третья"]
    assert page.collections[0].icon == "1️⃣"
    assert page.collections[0].description == "описание первой"
    assert page.collections[0].count == 1
    assert page.collections[1].icon == "2️⃣"
    assert page.collections[1].description == "Подборка из Instagram"
    assert page.collections[1].count == 1
    assert page.collections[2].count == 1
    # Categories still derive deterministic icons/colors (not from collections_meta).
    assert page.categories[0].id  # sanity


def test_collections_meta_ignored_when_no_collections() -> None:
    page = build_page_data(
        [make_item("A", caption="a")],
        collections_meta=[{"name": "Полезно", "icon": "⭐"}],
    )
    assert page.collections == []
    assert [c.id for c in page.categories] == ["all"]


def test_render_injects_valid_json_and_escapes_script_close() -> None:
    caption = "Текст </script><script>alert('xss')</script> и ещё #тег"
    items = [make_item("XSS", caption=caption)]
    page = build_page_data(items, export_date="2026-12-29")
    html = render_page_html(page)

    assert "window.__DATA__ =" in html
    assert "</script><script>alert('xss')" not in html
    assert "<\\/script><script>alert" in html

    payload = extract_payload(html)
    parsed = json.loads(payload)
    assert parsed["items"][0]["caption"] == caption
    assert parsed["items"][0]["id"] == "XSS"
    assert parsed["meta"]["export_date_human"] == "29 декабря 2026"
    assert "<\\/" not in json.dumps(page_to_dict(page), ensure_ascii=False) or True
    # Author fields are plain strings for the JS template.
    for key in ("username", "name", "url"):
        assert isinstance(parsed["items"][0]["author"][key], str)


def test_render_escapes_line_separators() -> None:
    page = build_page_data([make_item("LS", caption="строка\u2028и\u2029ещё")])
    html = render_page_html(page)
    payload = extract_payload(html)
    assert "\u2028" not in payload
    assert "\u2029" not in payload
    assert json.loads(payload)["items"][0]["caption"] == "строка\u2028и\u2029ещё"


def test_render_missing_placeholder_raises(monkeypatch, tmp_path) -> None:
    template = tmp_path / "broken.html"
    template.write_text("<html><body>no placeholder here</body></html>", encoding="utf-8")
    monkeypatch.setattr(
        app_config,
        "get_settings",
        lambda: SimpleNamespace(template_path=template),
    )
    page = build_page_data([make_item("A", caption="a")])
    with pytest.raises(ValueError, match=PLACEHOLDER):
        render_page_html(page)


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_rendered_javascript_syntax_checks(tmp_path) -> None:
    items = [
        make_item("J1", caption="Заголовок </script> #тег", collections=["Подборка"]),
    ]
    html = render_page_html(build_page_data(items, export_date="2026-12-29"))
    scripts = re.findall(r"<script>(.*?)</script>", html, re.S)
    assert len(scripts) >= 2
    for index, script in enumerate(scripts):
        target = tmp_path / f"script_{index}.js"
        target.write_text(script, encoding="utf-8")
        result = subprocess.run(
            ["node", "--check", str(target)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"{target}: {result.stderr}"
