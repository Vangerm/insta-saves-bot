from __future__ import annotations

import io
import json
import zipfile
from datetime import UTC, date, datetime

import pytest

from app.parser import (
    ExportFormatError,
    ExportTooLargeError,
    parse_export_zip,
)


def make_zip(files: dict[str, str | bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            data = content.encode("utf-8") if isinstance(content, str) else content
            archive.writestr(name, data)
    return buffer.getvalue()


def utc_date(epoch: int) -> date:
    return datetime.fromtimestamp(epoch, tz=UTC).date()


OLD_FORMAT = {
    "saved_saved_media": [
        {
            "title": "anna.k",
            "string_map_data": {
                "Сохранено": {
                    "href": "https://www.instagram.com/reel/OLDreel1/?igsh=abc",
                    "timestamp": 1718409600,
                }
            },
        },
        {
            "title": "mike",
            "string_map_data": {
                "Saved on": {
                    "href": "https://www.instagram.com/p/OLDpost2/",
                    "timestamp": 1718409600 + 86400,
                }
            },
        },
        {
            "title": "broken",
            "string_map_data": {
                "Saved on": {"href": "https://example.com/reel/notinsta/", "timestamp": 1718409600}
            },
        },
    ]
}

NEW_FORMAT = [
    {
        "timestamp": 1790000000,
        "media": [],
        "fbid": "1",
        "label_values": [
            {
                "label": "URL",
                "value": "https://www.instagram.com/reel/NEWreel1/",
                "href": "https://www.instagram.com/reel/NEWreel1/",
            },
            {"label": "Légende", "value": "Super recette de pâtes #Cuisine #food #Food"},
            {"label": "Title", "value": "Recette rapide"},
            {
                "title": "Propriétaire",
                "dict": [],
                "label_values": [
                    {"label": "Nom", "value": "Chef Marie"},
                    {"label": "Nom d'utilisateur", "value": "chef_marie"},
                    {"label": "URL", "value": "https://linktr.ee/chefmarie"},
                ],
            },
        ],
    },
    {
        "timestamp": 1790000200,
        "media": [],
        "label_values": [
            {"label": "URL", "value": "https://www.instagram.com/p/NEWpost2/"},
            {"label": "Название", "value": "Рецепт борща"},
            {
                "label": "Владелец",
                "dict": [
                    {"label": "Имя", "value": "Иван Петров"},
                    {"label": "Имя пользователя", "value": "ivan_p"},
                    {"label": "Ссылка", "value": "instagram.com/ivan_p"},
                ],
                "label_values": [],
            },
        ],
    },
    {
        "timestamp": 1790000300,
        "media": [],
        "label_values": [
            {"label": "URL", "value": "https://example.com/reel/nope/"},
            {"label": "Caption", "value": "Not an instagram post"},
        ],
    },
    {"media": [], "timestamp": 1790000400},  # robust: no fields, skipped
    "garbage",  # robust: not a dict
]


def test_old_format_parsed() -> None:
    archive = parse_export_zip(make_zip({"your_instagram_activity/saved/saved_posts.json": json.dumps(OLD_FORMAT)}))
    assert len(archive.items) == 2
    first, second = archive.items
    assert first.shortcode == "OLDreel1"
    assert first.url == "https://www.instagram.com/reel/OLDreel1/"
    assert first.author.username == "anna.k"
    assert first.saved_at == utc_date(1718409600)
    assert first.caption == ""
    assert first.collections == []
    assert first.hashtags == []
    assert second.shortcode == "OLDpost2"
    assert second.url == "https://www.instagram.com/p/OLDpost2/"
    assert second.author.username == "mike"
    assert second.saved_at == utc_date(1718409600 + 86400)
    assert archive.meta["total"] == 2
    assert archive.meta["skipped_entries"] == 1


def test_old_format_accepts_binary_stream() -> None:
    raw = make_zip({"saved_posts.json": json.dumps(OLD_FORMAT)})
    archive = parse_export_zip(io.BytesIO(raw))
    assert len(archive.items) == 2


def test_new_format_localized_nested_owner() -> None:
    raw = make_zip({"saved_posts.json": json.dumps(NEW_FORMAT, ensure_ascii=False)})
    archive = parse_export_zip(raw)
    assert len(archive.items) == 2
    first, second = archive.items

    assert first.shortcode == "NEWreel1"
    assert first.url == "https://www.instagram.com/reel/NEWreel1/"
    assert first.caption == "Super recette de pâtes #Cuisine #food #Food"
    assert first.hashtags == ["cuisine", "food"]
    assert first.saved_at == utc_date(1790000000)
    assert first.author.username == "chef_marie"
    assert first.author.name == "Chef Marie"
    assert first.author.url == "https://linktr.ee/chefmarie"

    assert second.shortcode == "NEWpost2"
    assert second.caption == "Рецепт борща"  # fallback: longest non-URL text
    assert second.author.username == "ivan_p"
    assert second.author.name == "Иван Петров"
    assert second.author.url == "https://instagram.com/ivan_p"
    assert second.saved_at == utc_date(1790000200)


def test_new_format_wrapper_dict() -> None:
    wrapped = {"saved_saved_media": NEW_FORMAT[:1]}
    archive = parse_export_zip(make_zip({"saved_posts.json": json.dumps(wrapped, ensure_ascii=False)}))
    assert [item.shortcode for item in archive.items] == ["NEWreel1"]


def test_new_format_single_entry_wrapped_in_label_values() -> None:
    entry = {
        "title": "Owner",
        "label_values": [
            {"label": "Name", "value": "Bob"},
            {"label": "Username", "value": "bob_ig"},
        ],
        "dict": [{"label": "URL", "value": "https://www.instagram.com/reel/WRAP1/"}],
    }
    # Entry has no timestamp/media/fbid and has a title -> looks like a block; still
    # works when wrapped under a list because the URL is present in a nested dict.
    archive = parse_export_zip(make_zip({"saved_posts.json": json.dumps({"saved_saved_media": [entry]})}))
    assert archive.items == []
    # A regular entry with nested Owner block and missing timestamp is still parsed.
    entry2 = {
        "label_values": [
            {"label": "URL", "value": "https://www.instagram.com/reel/WRAP2/"},
            {
                "title": "Owner",
                "label_values": [
                    {"label": "Username", "value": "bob_ig"},
                    {"label": "Name", "value": "Bob"},
                ],
            },
        ],
        "media": [],
    }
    archive2 = parse_export_zip(make_zip({"saved_posts.json": json.dumps([entry2])}))
    assert [item.shortcode for item in archive2.items] == ["WRAP2"]
    assert archive2.items[0].saved_at is None
    assert archive2.items[0].author.username == "bob_ig"
    assert archive2.items[0].author.name == "Bob"


def test_json_lines_variant() -> None:
    lines = [
        json.dumps(NEW_FORMAT[0], ensure_ascii=False),
        json.dumps(
            {
                "saved_saved_media": [
                    {
                        "title": "line_user",
                        "string_map_data": {
                            "Saved on": {
                                "href": "https://www.instagram.com/reel/LINE2/",
                                "timestamp": 1718409600,
                            }
                        },
                    }
                ]
            }
        ),
        "",
    ]
    archive = parse_export_zip(make_zip({"saved_posts.json": "\n".join(lines)}))
    assert [item.shortcode for item in archive.items] == ["NEWreel1", "LINE2"]
    assert archive.items[1].author.username == "line_user"


def test_json_lines_concatenated_pretty_objects() -> None:
    text = json.dumps(NEW_FORMAT[0], indent=2) + "\n" + json.dumps(NEW_FORMAT[1], indent=2)
    archive = parse_export_zip(make_zip({"saved_posts.json": text}))
    assert [item.shortcode for item in archive.items] == ["NEWreel1", "NEWpost2"]


def test_hashtags_normalized_and_deduped() -> None:
    entry = {
        "timestamp": 1790000000,
        "media": [],
        "label_values": [
            {"label": "URL", "value": "https://www.instagram.com/reel/TAGS1/"},
            {"label": "Caption", "value": "Текст #Food #food #Еда #FOOD #вкусно"},
        ],
    }
    archive = parse_export_zip(make_zip({"saved_posts.json": json.dumps([entry], ensure_ascii=False)}))
    item = archive.items[0]
    assert item.hashtags == ["food", "еда", "вкусно"]
    assert item.normalized_hashtags() == ["food", "еда", "вкусно"]


def test_empty_saved_posts_returns_empty_archive() -> None:
    archive = parse_export_zip(make_zip({"saved_posts.json": "[]"}))
    assert archive.items == []
    assert archive.meta["total"] == 0


def test_collections_file_merges_and_adds_items() -> None:
    posts = {
        "saved_saved_media": [
            {
                "title": "anna.k",
                "string_map_data": {
                    "Saved on": {
                        "href": "https://www.instagram.com/reel/OLDreel1/",
                        "timestamp": 1718409600,
                    }
                },
            },
            {
                "title": "mike",
                "string_map_data": {
                    "Saved on": {
                        "href": "https://www.instagram.com/p/OLDpost2/",
                        "timestamp": 1718409600,
                    }
                },
            },
        ]
    }
    collections = {
        "saved_collections": [
            {
                "title": "Collection",
                "string_map_data": {
                    "Name": {"value": "Рецепты"},
                    "Creation Time": {"timestamp": 1718000000},
                },
            },
            {
                "title": "anna.k",
                "string_map_data": {
                    "Name": {"href": "https://www.instagram.com/reel/OLDreel1/", "value": "anna.k"},
                    "Added Time": {"timestamp": 1718500000},
                },
            },
            {
                "title": "Collection",
                "string_map_data": {"Name": {"value": "Путешествия"}},
            },
            {
                "title": "traveller",
                "string_map_data": {
                    "Name": {"href": "https://www.instagram.com/p/ONLYCOL/", "value": "traveller"},
                    "Added Time": {"timestamp": 1718600000},
                },
            },
            {
                "title": "Collection",
                "string_map_data": {"Name": {"value": "Путешествия"}},
            },
            {
                "title": "anna.k",
                "string_map_data": {
                    "Name": {"href": "https://www.instagram.com/reel/OLDreel1/", "value": "anna.k"},
                    "Added Time": {"timestamp": 1718409500},
                },
            },
        ]
    }
    raw = make_zip(
        {
            "saved/saved_posts.json": json.dumps(posts, ensure_ascii=False),
            "saved/saved_collections.json": json.dumps(collections, ensure_ascii=False),
        }
    )
    archive = parse_export_zip(raw)
    by_code = {item.shortcode: item for item in archive.items}
    assert list(by_code) == ["OLDreel1", "OLDpost2", "ONLYCOL"]

    assert by_code["OLDreel1"].collections == ["Рецепты", "Путешествия"]
    assert by_code["OLDreel1"].saved_at == utc_date(1718409600)  # original saved_posts date kept

    only = by_code["ONLYCOL"]
    assert only.url == "https://www.instagram.com/p/ONLYCOL/"
    assert only.collections == ["Путешествия"]
    assert only.saved_at == utc_date(1718600000)
    assert only.author.username == "traveller"
    assert only.caption == ""

    # OLDpost2 was not in collections -> untouched.
    assert by_code["OLDpost2"].collections == []
    assert archive.meta["collections"] == ["Рецепты", "Путешествия"]
    assert archive.meta["has_collections"] is True
    assert archive.meta["collections_error"] is False


def test_collections_new_style_label_values() -> None:
    collections = [
        {
            "title": "Collection",
            "label_values": [
                {"label": "Nom", "value": "Idées"},
                {"label": "Date de création", "value": "1718000000"},
            ],
        },
        {
            "timestamp": 1718700000,
            "label_values": [
                {"label": "URL", "value": "https://www.instagram.com/reel/CLNEW/"},
                {"label": "Nom", "value": "auteur"},
            ],
        },
    ]
    raw = make_zip(
        {
            "saved_posts.json": "[]",
            "saved_collections.json": json.dumps(collections, ensure_ascii=False),
        }
    )
    archive = parse_export_zip(raw)
    assert len(archive.items) == 1
    item = archive.items[0]
    assert item.shortcode == "CLNEW"
    assert item.collections == ["Idées"]
    assert item.saved_at == utc_date(1718700000)
    assert item.author.username == "auteur"


def test_malformed_zip_raises_format_error() -> None:
    with pytest.raises(ExportFormatError):
        parse_export_zip(b"this is definitely not a zip file")


def test_missing_saved_posts_raises_format_error() -> None:
    raw = make_zip({"saved_collections.json": "[]"})
    with pytest.raises(ExportFormatError, match="saved_posts.json"):
        parse_export_zip(raw)


def test_invalid_json_raises_format_error() -> None:
    raw = make_zip({"saved_posts.json": "{not valid json"})
    with pytest.raises(ExportFormatError):
        parse_export_zip(raw)


def test_corrupt_collections_is_not_fatal() -> None:
    raw = make_zip(
        {
            "saved_posts.json": json.dumps(OLD_FORMAT),
            "saved_collections.json": "{broken",
        }
    )
    archive = parse_export_zip(raw)
    assert len(archive.items) == 2
    assert archive.meta["collections_error"] is True


def test_entry_count_guard() -> None:
    raw = make_zip(
        {
            "saved_posts.json": json.dumps(OLD_FORMAT),
            "a.txt": "a",
            "b.txt": "b",
            "c.txt": "c",
        }
    )
    with pytest.raises(ExportTooLargeError):
        parse_export_zip(raw, max_entries=3)
    # Exactly at the limit is fine.
    assert parse_export_zip(raw, max_entries=4).meta["total"] == 2


def test_unpacked_size_guard() -> None:
    raw = make_zip({"saved_posts.json": json.dumps(OLD_FORMAT)})
    with pytest.raises(ExportTooLargeError):
        parse_export_zip(raw, max_unpacked_bytes=100)
    assert parse_export_zip(raw, max_unpacked_bytes=1024 * 1024).meta["total"] == 2


def test_zip_slip_names_are_not_extracted(tmp_path, monkeypatch) -> None:
    raw = make_zip({"../../evil/saved_posts.json": json.dumps(OLD_FORMAT)})
    monkeypatch.chdir(tmp_path)
    archive = parse_export_zip(raw)
    assert len(archive.items) == 2
    assert list(tmp_path.iterdir()) == []
    assert not (tmp_path.parent.parent / "evil").exists()


def test_windows_style_separators_in_archive() -> None:
    # zipfile stores the name verbatim; a backslash path must still be found.
    raw = make_zip({"your_instagram_activity\\saved\\saved_posts.json": json.dumps(OLD_FORMAT)})
    archive = parse_export_zip(raw)
    assert len(archive.items) == 2


def test_missing_fields_never_crash() -> None:
    entries = [
        {},
        {"label_values": "oops"},
        {"label_values": [None, 42, {"label": 5, "value": {"x": 1}}]},
        {"label_values": [{"label": "URL", "href": None, "value": "https://www.instagram.com/reel/ODD1/"}]},
        {"string_map_data": {"Saved on": "nope"}},
        {"timestamp": "not-a-number", "label_values": [{"label": "URL", "value": "https://www.instagram.com/tv/TV1/"}]},
    ]
    archive = parse_export_zip(
        make_zip({"saved_posts.json": json.dumps(entries, ensure_ascii=False)})
    )
    assert [item.shortcode for item in archive.items] == ["ODD1", "TV1"]
    assert archive.items[0].saved_at is None
    assert archive.items[1].saved_at is None
    assert archive.items[1].url == "https://www.instagram.com/tv/TV1/"


def test_flat_owner_label_and_handle_fallbacks() -> None:
    entries = [
        {
            "timestamp": 1790000000,
            "media": [],
            "label_values": [
                {"label": "URL", "value": "https://www.instagram.com/reel/FLAT1/"},
                {"label": "Caption", "value": "Café crème et croissants maison"},
                {"label": "Владелец", "value": "@coffee_lover"},
            ],
        },
        {
            "timestamp": 1790000000,
            "media": [],
            "label_values": [
                {"label": "URL", "value": "https://www.instagram.com/reel/FLAT2/"},
                {"label": "Caption", "value": "Short"},
            ],
        },
    ]
    archive = parse_export_zip(make_zip({"saved_posts.json": json.dumps(entries, ensure_ascii=False)}))
    first, second = archive.items
    assert first.author.username == "coffee_lover"
    assert first.caption == "Café crème et croissants maison"
    assert second.author.username == ""
    assert second.caption == "Short"  # labelled caption wins even when short


def test_timestamp_in_milliseconds_and_ignored_invalid() -> None:
    entry = {
        "timestamp": 1718409600000,
        "media": [],
        "label_values": [
            {"label": "URL", "value": "https://www.instagram.com/reel/MS1/"},
            {"label": "Caption", "value": "Millisecond timestamp test"},
        ],
    }
    archive = parse_export_zip(make_zip({"saved_posts.json": json.dumps([entry])}))
    assert archive.items[0].saved_at == utc_date(1718409600)
