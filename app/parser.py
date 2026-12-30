"""Instagram export zip parser.

Implemented by the parser workstream. Pure, sync, no DB.
"""
from __future__ import annotations

from typing import BinaryIO

from .schemas import ParsedArchive


class ExportError(Exception):
    """Base error for unreadable / invalid exports."""


class ExportTooLargeError(ExportError):
    pass


class ExportFormatError(ExportError):
    pass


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
    raise NotImplementedError
