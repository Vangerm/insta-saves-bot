"""Instagram export zip parser.

Pure, sync, no DB. Reads ``saved_posts.json`` (and ``saved_collections.json``
when present) straight from the zip stream — members are never extracted to
disk. Supports the old ``string_map_data`` layout, the new 2026+ list /
``label_values`` layout (including localized labels and nested Owner blocks)
and JSON-lines files.
"""
from __future__ import annotations

import io
import json
import re
import zipfile
import zlib
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import PurePosixPath
from typing import Any, BinaryIO

from .schemas import Author, ParsedArchive, ParsedItem, extract_hashtags

POSTS_FILE = "saved_posts.json"
COLLECTIONS_FILE = "saved_collections.json"

_IG_POST_RE = re.compile(
    r"(?:https?://)?(?:[a-z0-9-]+\.)*instagram\.com/(p|reel|reels|tv)/([A-Za-z0-9_-]+)",
    re.IGNORECASE,
)
_IG_PROFILE_RE = re.compile(
    r"^(?:https?://)?(?:[a-z0-9-]+\.)*instagram\.com/([A-Za-z0-9._]+)/?(?:[?#].*)?$",
    re.IGNORECASE,
)
_IG_RESERVED_SEGMENTS = {
    "p",
    "reel",
    "reels",
    "tv",
    "stories",
    "explore",
    "accounts",
    "direct",
    "about",
}
_URL_LIKE_RE = re.compile(
    r"^(?:https?://|//|www\.)|^[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+(?:/.*)?$", re.IGNORECASE
)
_HANDLE_RE = re.compile(r"^[A-Za-z0-9._]{1,64}$")

_OWNER_KEYWORDS = (
    "owner",
    "propriétaire",
    "proprietaire",
    "propriétair",
    "proprietair",
    "владелец",
    "автор",
    "author",
    "auteur",
    "besitzer",
    "eigenaar",
    "titular",
    "posiadacz",
    "właściciel",
    "wlasciciel",
    "sahip",
    "所有者",
    "作者",
    "オーナー",
    "소유자",
    "المالك",
    "مؤلف",
    "ιδιοκτήτης",
    "omistaja",
    "ägare",
    "agare",
    "vlasnik",
    "lastnik",
    "proprietário",
    "proprietario",
    "pemilik",
)
_USERNAME_KEYWORDS = (
    "username",
    "user name",
    "имя пользователя",
    "логин",
    "login",
    "ник",
    "nickname",
    "nom d'utilisateur",
    "nom d’utilisateur",
    "nom d\u2019utilisateur",
    "identifiant",
    "usuario",
    "benutzername",
    "gebruikersnaam",
    "nome utente",
    "kullanıcı adı",
    "用户名",
    "ユーザー名",
    "اسم المستخدم",
    "nazwa użytkownika",
    "korisničko ime",
)
_NAME_KEYWORDS = (
    "name",
    "nom",
    "имя",
    "nome",
    "nombre",
    "naam",
    "display name",
    "full name",
    "полное имя",
    "имя и фамилия",
    "nom complet",
    "nombre completo",
    "vollständiger name",
    "название",
    "наименование",
    "collection name",
    "nom de la collection",
    "nombre de la colección",
    "اسم",
    "名前",
    "姓名",
)
_CAPTION_KEYWORDS = (
    "caption",
    "légende",
    "legende",
    "подпись",
    "подпис",
    "описание",
    "descrip",
    "beschrift",
    "onderschrift",
    "bijschrift",
    "pie de foto",
    "legenda",
    "podpis",
    "opis",
    "说明",
    "描述",
    "キャプション",
    "説明",
    "تسمية",
)
_URL_LABEL_KEYWORDS = (
    "url",
    "link",
    "lien",
    "ссылк",
    "enlace",
    "website",
    "site",
    "сайт",
    "блог",
)
_DATE_LABEL_KEYWORDS = (
    "time",
    "date",
    "дата",
    "время",
    "date de",
    "fecha",
    "zeit",
    "datum",
    "tijd",
    "created",
    "creation",
    "added",
    "saved",
    "сохран",
    "добавл",
    "создан",
)
_BLOCK_TITLES = {"collection", "коллекция", "подборка", "saved", "collection name"}


class ExportError(Exception):
    """Base error for unreadable / invalid exports."""


class ExportTooLargeError(ExportError):
    pass


class ExportFormatError(ExportError):
    pass


@dataclass
class _Fact:
    label: str
    value: str
    href: str
    timestamp: Any
    ctx: tuple[str, ...]


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return ""


def _canonical_post_url(kind: str, shortcode: str) -> str:
    kind = kind.lower()
    if kind == "reels":
        kind = "reel"
    return f"https://www.instagram.com/{kind}/{shortcode}/"


def _find_post_link(facts: list[_Fact]) -> tuple[re.Match[str] | None, _Fact | None]:
    for fact in facts:
        for candidate in (fact.href, fact.value):
            if not candidate:
                continue
            match = _IG_POST_RE.search(candidate)
            if match:
                return match, fact
    return None, None


def _profile_from_url(value: str) -> str:
    match = _IG_PROFILE_RE.match(value.strip())
    if not match:
        return ""
    segment = match.group(1)
    if segment.casefold() in _IG_RESERVED_SEGMENTS:
        return ""
    return _clean_username(segment)


def _looks_like_url(value: str) -> bool:
    value = value.strip()
    if not value or " " in value:
        return False
    return bool(_URL_LIKE_RE.match(value))


def _normalize_link(value: str) -> str:
    value = _text(value)
    if not value or " " in value:
        return ""
    if value.startswith("//"):
        value = "https:" + value
    if re.match(r"^https?://", value, re.IGNORECASE):
        return value
    if re.match(r"^www\.", value, re.IGNORECASE) or re.match(
        r"^[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+(?:/.*)?$", value
    ):
        return "https://" + value
    return ""


def _clean_username(value: str) -> str:
    raw = _text(value)
    if not raw:
        return ""
    lowered = raw.casefold()
    if "://" in raw or lowered.startswith("www.") or "instagram.com/" in lowered:
        return _profile_from_url(raw)
    cleaned = raw.lstrip("@").strip()
    if not cleaned or " " in cleaned or "/" in cleaned:
        return ""
    if not _HANDLE_RE.match(cleaned):
        return ""
    if set(cleaned) == {"."}:
        return ""
    return cleaned


def _is_owner_title(value: str) -> bool:
    normalized = value.casefold().strip().rstrip(":")
    if not normalized:
        return False
    return any(word in normalized for word in _OWNER_KEYWORDS)


def _label_is_username(label: str) -> bool:
    normalized = label.casefold().strip()
    return any(word in normalized for word in _USERNAME_KEYWORDS)


def _label_is_name(label: str) -> bool:
    normalized = label.casefold().strip().rstrip(":")
    if not normalized or _label_is_username(label):
        return False
    return normalized in _NAME_KEYWORDS or any(
        word in normalized for word in ("display name", "full name", "полное имя", "nom complet")
    )


def _label_is_caption(label: str) -> bool:
    normalized = label.casefold().strip()
    return any(word in normalized for word in _CAPTION_KEYWORDS)


def _label_is_url(label: str) -> bool:
    normalized = label.casefold().strip()
    return any(word in normalized for word in _URL_LABEL_KEYWORDS)


def _label_is_dateish(label: str) -> bool:
    normalized = label.casefold().strip()
    return any(word in normalized for word in _DATE_LABEL_KEYWORDS)


def _epoch_to_date(value: Any) -> date | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        ts = float(value.strip()) if isinstance(value, str) else float(value)
    except (TypeError, ValueError):
        return None
    if ts != ts or ts <= 0:  # NaN / non-positive
        return None
    if ts > 1e11:  # milliseconds
        ts /= 1000.0
    try:
        parsed = datetime.fromtimestamp(ts, tz=UTC).date()
    except (OverflowError, OSError, ValueError):
        return None
    if not (date(2000, 1, 1) <= parsed <= date(2101, 1, 1)):
        return None
    return parsed


def _first_date(values: list[Any]) -> date | None:
    for value in values:
        parsed = _epoch_to_date(value)
        if parsed is not None:
            return parsed
    return None


def _normalize_hashtags(caption: str) -> list[str]:
    seen: list[str] = []
    for tag in extract_hashtags(caption or ""):
        value = tag.lstrip("#").strip().lower()
        if value and value not in seen:
            seen.append(value)
    return seen


# --------------------------------------------------------------------------- #
# zip reading
# --------------------------------------------------------------------------- #


_ZIP_ERRORS = (
    zipfile.BadZipFile,
    zipfile.LargeZipFile,
    EOFError,
    zlib.error,
    RuntimeError,
    NotImplementedError,
)


def _member_basename(info: zipfile.ZipInfo) -> str:
    # Zip-slip-ish names are harmless here: we never touch the filesystem.
    name = info.filename.replace("\\", "/")
    parts = [part for part in PurePosixPath(name).parts if part not in ("", ".", "/")]
    return parts[-1].lower() if parts else ""


def _find_member(infos: list[zipfile.ZipInfo], filename: str) -> zipfile.ZipInfo | None:
    candidates: list[tuple[int, str, zipfile.ZipInfo]] = []
    for info in infos:
        if info.is_dir():
            continue
        if _member_basename(info) != filename:
            continue
        parts = [part for part in PurePosixPath(info.filename.replace("\\", "/")).parts if part]
        candidates.append((len(parts), info.filename, info))
    if not candidates:
        return None
    candidates.sort(key=lambda entry: (entry[0], entry[1]))
    return candidates[0][2]


class _ReadBudget:
    """Bounded reads so a lying zip header cannot blow memory."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.used = 0

    def read(self, archive: zipfile.ZipFile, info: zipfile.ZipInfo) -> bytes:
        remaining = self.limit - self.used
        if remaining < 0:
            raise ExportTooLargeError("Archive exceeds the uncompressed size limit")
        chunks: list[bytes] = []
        size = 0
        with archive.open(info) as handle:
            while True:
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > remaining:
                    raise ExportTooLargeError("Archive exceeds the uncompressed size limit")
                chunks.append(chunk)
        self.used += size
        return b"".join(chunks)


def _decode_json_docs(raw: bytes, filename: str) -> list[Any]:
    text = raw.decode("utf-8-sig", errors="replace").strip()
    if not text:
        return []
    try:
        return [json.loads(text)]
    except json.JSONDecodeError:
        pass

    docs: list[Any] = []
    decoder = json.JSONDecoder()
    index = 0
    length = len(text)
    while index < length:
        while index < length and text[index].isspace():
            index += 1
        if index >= length:
            break
        try:
            obj, end = decoder.raw_decode(text, index)
        except json.JSONDecodeError as exc:
            # JSON-lines fallback: keep whatever complete lines parse.
            line_docs: list[Any] = []
            for line in text.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    line_docs.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
            if line_docs:
                return line_docs
            if docs:
                return docs
            raise ExportFormatError(f"{filename} is not valid JSON") from exc
        docs.append(obj)
        index = end
    if not docs:
        raise ExportFormatError(f"{filename} contains no JSON")
    return docs


# --------------------------------------------------------------------------- #
# structural extraction
# --------------------------------------------------------------------------- #


def _collect_facts(node: Any, ctx: tuple[str, ...], out: list[_Fact]) -> None:
    if isinstance(node, list):
        for child in node:
            _collect_facts(child, ctx, out)
        return
    if not isinstance(node, dict):
        return

    title = _text(node.get("title"))
    has_lv = isinstance(node.get("label_values"), list)
    has_dict = isinstance(node.get("dict"), (list, dict))
    has_smd = isinstance(node.get("string_map_data"), dict)
    local_ctx = ctx
    if title and (has_lv or has_dict):
        local_ctx = (*ctx, title)

    if has_smd:
        for raw_label, obj in node["string_map_data"].items():
            label = str(raw_label).strip()
            if isinstance(obj, dict):
                out.append(
                    _Fact(
                        label=label,
                        value=_text(obj.get("value")),
                        href=_text(obj.get("href")),
                        timestamp=obj.get("timestamp"),
                        ctx=local_ctx,
                    )
                )
            elif isinstance(obj, (str, int, float)) and not isinstance(obj, bool):
                out.append(_Fact(label=label, value=str(obj), href="", timestamp=None, ctx=local_ctx))

    if has_lv:
        for item in node["label_values"]:
            if not isinstance(item, dict):
                continue
            item_title = _text(item.get("title"))
            item_children = isinstance(item.get("dict"), (list, dict)) or isinstance(
                item.get("label_values"), list
            )
            if item_title and item_children and "label" not in item:
                # Nested titled block, e.g. {"title": "Owner", "dict": [...], "label_values": [...]}
                _collect_facts(item, local_ctx, out)
                continue
            label = _text(item.get("label"))
            value = _text(item.get("value"))
            href = _text(item.get("href"))
            if label or value or href:
                out.append(
                    _Fact(
                        label=label,
                        value=value,
                        href=href,
                        timestamp=item.get("timestamp"),
                        ctx=local_ctx,
                    )
                )
            sub_ctx = (*local_ctx, label) if label else local_ctx
            if isinstance(item.get("dict"), (list, dict)):
                _collect_facts(item["dict"], sub_ctx, out)
            if isinstance(item.get("label_values"), list):
                _collect_facts(item["label_values"], sub_ctx, out)
            if isinstance(item.get("value"), (list, dict)):
                _collect_facts(item["value"], sub_ctx, out)

    if has_dict:
        _collect_facts(node["dict"], local_ctx, out)

    if not (has_smd or has_lv or has_dict):
        leaf_label = _text(node.get("label")) or title
        leaf_value = _text(node.get("value"))
        leaf_href = _text(node.get("href"))
        if leaf_label or leaf_value or leaf_href:
            out.append(
                _Fact(
                    label=leaf_label,
                    value=leaf_value,
                    href=leaf_href,
                    timestamp=node.get("timestamp"),
                    ctx=local_ctx,
                )
            )


def _is_entry(node: dict[str, Any]) -> bool:
    if isinstance(node.get("string_map_data"), dict):
        return True
    label_values = node.get("label_values")
    if isinstance(label_values, list):
        if "media" in node or "fbid" in node or "timestamp" in node:
            return True
        if "title" not in node:
            return True
    return False


def _collect_entries(node: Any, out: list[dict[str, Any]]) -> None:
    if isinstance(node, list):
        for child in node:
            _collect_entries(child, out)
        return
    if not isinstance(node, dict):
        return
    if _is_entry(node):
        out.append(node)
        return
    for key, value in node.items():
        if key == "media":
            continue
        if isinstance(value, (dict, list)):
            _collect_entries(value, out)


# --------------------------------------------------------------------------- #
# saved_posts.json
# --------------------------------------------------------------------------- #


def _extract_caption(facts: list[_Fact], author_username: str) -> str:
    labelled: list[str] = []
    for fact in facts:
        if any(_is_owner_title(part) for part in fact.ctx):
            continue
        if _label_is_caption(fact.label) and fact.value:
            if _IG_POST_RE.search(fact.value) or _looks_like_url(fact.value):
                continue
            labelled.append(fact.value)
    if labelled:
        return max(labelled, key=len)

    candidates: list[str] = []
    for fact in facts:
        if any(_is_owner_title(part) for part in fact.ctx):
            continue
        if fact.label and _is_owner_title(fact.label):
            continue
        value = fact.value
        if len(value) < 10:
            continue
        if _IG_POST_RE.search(value) or _looks_like_url(value):
            continue
        if _label_is_url(fact.label) or _label_is_username(fact.label):
            continue
        if _label_is_dateish(fact.label):
            continue
        if author_username and value.lstrip("@") == author_username:
            continue
        candidates.append(value)
    if candidates:
        return max(candidates, key=len)
    return ""


def _owner_url(facts: list[_Fact]) -> str:
    for fact in facts:
        if fact.label and _label_is_url(fact.label):
            for candidate in (fact.href, fact.value):
                link = _normalize_link(candidate)
                if link and not _IG_POST_RE.search(link):
                    return link
    for fact in facts:
        for candidate in (fact.href, fact.value):
            link = _normalize_link(candidate)
            if link and not _IG_POST_RE.search(link):
                return link
    return ""


def _extract_author(entry: dict[str, Any], facts: list[_Fact]) -> Author:
    username = ""
    name = ""
    old_style = isinstance(entry.get("string_map_data"), dict) and not isinstance(
        entry.get("label_values"), list
    )
    title = _text(entry.get("title"))
    if old_style and title:
        username = _clean_username(title)

    owner_facts = [fact for fact in facts if any(_is_owner_title(part) for part in fact.ctx)]
    flat_owner = [
        fact for fact in facts if fact.label and _is_owner_title(fact.label) and not fact.ctx
    ]

    for fact in owner_facts:
        if not fact.label:
            continue
        if not username and _label_is_username(fact.label):
            username = _clean_username(fact.value) or _clean_username(fact.href)
        elif not name and _label_is_name(fact.label) and fact.value and not _looks_like_url(fact.value):
            name = fact.value

    for fact in flat_owner:
        candidate = fact.value or fact.href
        profile = _profile_from_url(candidate)
        if profile:
            username = username or profile
        elif not username and _clean_username(candidate):
            username = _clean_username(candidate)
        elif not name and candidate and not _looks_like_url(candidate):
            name = candidate

    author_url = _owner_url(owner_facts) or _owner_url(flat_owner)
    if not username and author_url:
        username = _profile_from_url(author_url)
    if not username:
        for fact in [*owner_facts, *facts]:
            if not fact.label or not _label_is_username(fact.label):
                continue
            username = _clean_username(fact.value) or _profile_from_url(fact.href)
            if username:
                break
    if not username:
        for fact in owner_facts:
            profile = _profile_from_url(fact.href) or _profile_from_url(fact.value)
            if profile:
                username = profile
                break
    if not username and not owner_facts and not flat_owner:
        for fact in facts:
            if fact.value.startswith("@"):
                handle = _clean_username(fact.value)
                if handle:
                    username = handle
                    break
    return Author(username=username, name=name, url=author_url)


def _item_from_entry(entry: dict[str, Any]) -> ParsedItem | None:
    facts: list[_Fact] = []
    _collect_facts(entry, (), facts)
    match, url_fact = _find_post_link(facts)
    if not match:
        return None
    shortcode = match.group(2)
    url = _canonical_post_url(match.group(1), shortcode)
    author = _extract_author(entry, facts)
    caption = _extract_caption(facts, author.username).strip()

    timestamps: list[Any] = []
    if url_fact is not None:
        timestamps.append(url_fact.timestamp)
    timestamps.append(entry.get("timestamp"))
    timestamps.extend(fact.timestamp for fact in facts)
    saved_at = _first_date(timestamps)

    hashtags = _normalize_hashtags(caption)
    return ParsedItem(
        shortcode=shortcode,
        url=url,
        author=author,
        caption=caption,
        saved_at=saved_at,
        collections=[],
        hashtags=hashtags,
    )


# --------------------------------------------------------------------------- #
# saved_collections.json
# --------------------------------------------------------------------------- #


def _collect_collection_records(node: Any, out: list[dict[str, Any]]) -> None:
    if isinstance(node, list):
        for child in node:
            _collect_collection_records(child, out)
        return
    if not isinstance(node, dict):
        return
    if "label" not in node and (
        isinstance(node.get("string_map_data"), dict) or isinstance(node.get("label_values"), list)
    ):
        out.append(node)
        return
    for key, value in node.items():
        if key == "media":
            continue
        if isinstance(value, (dict, list)):
            _collect_collection_records(value, out)


def _collection_header_name(record: dict[str, Any], facts: list[_Fact]) -> str:
    for fact in facts:
        if not fact.value or _IG_POST_RE.search(fact.value) or _looks_like_url(fact.value):
            continue
        if fact.label and _label_is_name(fact.label):
            return fact.value.strip()
        if fact.label and fact.label.casefold().strip() in _BLOCK_TITLES:
            return fact.value.strip()
    for fact in facts:
        if not fact.value or _IG_POST_RE.search(fact.value) or _looks_like_url(fact.value):
            continue
        if fact.label and (_label_is_dateish(fact.label) or _label_is_username(fact.label)):
            continue
        if fact.label and _label_is_url(fact.label):
            continue
        return fact.value.strip()
    title = _text(record.get("title"))
    if title and title.casefold() not in _BLOCK_TITLES:
        return title
    return ""


def _parse_collection_records(
    records: list[dict[str, Any]],
) -> list[tuple[str, str, str, date | None, str]]:
    parsed: list[tuple[str, str, str, date | None, str]] = []
    current = ""
    for record in records:
        facts: list[_Fact] = []
        _collect_facts(record, (), facts)
        match, url_fact = _find_post_link(facts)
        if match:
            shortcode = match.group(2)
            url = _canonical_post_url(match.group(1), shortcode)
            timestamps: list[Any] = []
            if url_fact is not None:
                timestamps.append(url_fact.timestamp)
            timestamps.extend(fact.timestamp for fact in facts)
            timestamps.append(record.get("timestamp"))
            saved_at = _first_date(timestamps)

            username = ""
            for fact in facts:
                if not fact.value:
                    continue
                if fact.href and shortcode in fact.href:
                    username = _clean_username(fact.value)
                    if username:
                        break
            if not username:
                for fact in facts:
                    if not fact.value:
                        continue
                    if _IG_POST_RE.search(fact.value):
                        continue
                    candidate = _clean_username(fact.value)
                    if candidate:
                        username = candidate
                        break
            if not username:
                username = _clean_username(_text(record.get("title")))
            parsed.append((current, shortcode, url, saved_at, username))
            continue
        header = _collection_header_name(record, facts)
        if header:
            current = header
    return parsed


# --------------------------------------------------------------------------- #
# public API
# --------------------------------------------------------------------------- #


def parse_export_zip(
    data: bytes | BinaryIO,
    *,
    max_unpacked_bytes: int = 600 * 1024 * 1024,
    max_entries: int = 5000,
) -> ParsedArchive:
    """Read `saved_posts.json` (and `saved_collections.json` if present) from an
    official Instagram "Download your information" zip and return normalized items.

    Must handle both export flavors:
    - old: {"saved_saved_media": [{"title": username, "string_map_data": {"Saved on": {"href", "timestamp"}}}]}
    - new (2026+): list of {"timestamp", "label_values": [...], ...} with nested dicts/labels
      (labels may be localized; detect by structure: href with instagram.com, caption text, owner).
    Must never extract to disk; guard against too many entries / huge uncompressed size.
    """
    if isinstance(data, (bytes, bytearray, memoryview)):
        data = io.BytesIO(data)
    try:
        archive = zipfile.ZipFile(data)
    except _ZIP_ERRORS as exc:
        raise ExportFormatError("File is not a readable zip archive") from exc
    except (OSError, ValueError) as exc:
        raise ExportFormatError("File is not a readable zip archive") from exc

    with archive:
        try:
            infos = archive.infolist()
            if len(infos) > max_entries:
                raise ExportTooLargeError(
                    f"Archive contains {len(infos)} entries (limit is {max_entries})"
                )
            declared_size = sum(max(0, info.file_size) for info in infos)
            if declared_size > max_unpacked_bytes:
                raise ExportTooLargeError(
                    f"Archive unpacks to {declared_size} bytes (limit is {max_unpacked_bytes})"
                )

            posts_info = _find_member(infos, POSTS_FILE)
            if posts_info is None:
                raise ExportFormatError(f"{POSTS_FILE} was not found in the archive")
            collections_info = _find_member(infos, COLLECTIONS_FILE)

            budget = _ReadBudget(max_unpacked_bytes)
            posts_raw = budget.read(archive, posts_info)
            posts_docs = _decode_json_docs(posts_raw, POSTS_FILE)
            if not posts_docs:
                raise ExportFormatError(f"{POSTS_FILE} is empty")

            collection_docs: list[Any] = []
            collections_error = False
            if collections_info is not None:
                try:
                    collections_raw = budget.read(archive, collections_info)
                    if collections_raw.strip():
                        collection_docs = _decode_json_docs(collections_raw, COLLECTIONS_FILE)
                except ExportTooLargeError:
                    raise
                except (ExportError, *_ZIP_ERRORS):
                    collections_error = True
                    collection_docs = []
        except ExportError:
            raise
        except _ZIP_ERRORS as exc:
            raise ExportFormatError("Corrupt zip archive") from exc

    entries: list[dict[str, Any]] = []
    for doc in posts_docs:
        _collect_entries(doc, entries)

    items_by_code: dict[str, ParsedItem] = {}
    order: list[str] = []
    skipped = 0
    for entry in entries:
        item = _item_from_entry(entry)
        if item is None:
            skipped += 1
            continue
        existing = items_by_code.get(item.shortcode)
        if existing is None:
            items_by_code[item.shortcode] = item
            order.append(item.shortcode)
            continue
        # Duplicate saved_posts entries: prefer the richer one.
        if not existing.caption and item.caption:
            existing.caption = item.caption
            existing.hashtags = item.hashtags
        if existing.saved_at is None and item.saved_at is not None:
            existing.saved_at = item.saved_at
        if not existing.author.username and item.author.username:
            existing.author = item.author

    collection_records: list[dict[str, Any]] = []
    for doc in collection_docs:
        _collect_collection_records(doc, collection_records)
    collection_items = _parse_collection_records(collection_records)

    for collection, shortcode, url, saved_at, username in collection_items:
        collection = (collection or "").strip()
        existing = items_by_code.get(shortcode)
        if existing is None:
            item = ParsedItem(
                shortcode=shortcode,
                url=url,
                author=Author(username=username),
                caption="",
                saved_at=saved_at,
                collections=[collection] if collection else [],
                hashtags=[],
            )
            items_by_code[shortcode] = item
            order.append(shortcode)
            continue
        if collection and collection not in existing.collections:
            existing.collections.append(collection)
        if existing.saved_at is None and saved_at is not None:
            existing.saved_at = saved_at
        if not existing.author.username and username:
            existing.author = Author(
                username=username,
                name=existing.author.name,
                url=existing.author.url,
            )

    items = [items_by_code[code] for code in order]
    collection_names: list[str] = []
    for item in items:
        for name in item.collections:
            if name not in collection_names:
                collection_names.append(name)

    meta = {
        "total": len(items),
        "saved_posts_entries": len(entries),
        "skipped_entries": skipped,
        "collection_items": len(collection_items),
        "collections": collection_names,
        "has_collections": collections_info is not None,
        "collections_error": collections_error,
    }
    return ParsedArchive(meta=meta, items=items)
