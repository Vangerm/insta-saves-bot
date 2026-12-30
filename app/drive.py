"""Google Drive client (service account or API key).

Implemented by the drive workstream.
"""
from __future__ import annotations

from dataclasses import dataclass

from .config import Settings


class DriveError(Exception):
    pass


class DriveNotConfiguredError(DriveError):
    pass


@dataclass(frozen=True)
class DriveTarget:
    kind: str  # "file" | "folder"
    id: str


@dataclass(frozen=True)
class DriveFile:
    file_id: str
    name: str
    data: bytes
    md5: str | None = None
    modified_time: str | None = None


def parse_drive_link(url: str) -> DriveTarget:
    """Parse https://drive.google.com/drive/folders/<id>, /file/d/<id>/view,
    open?id=<id>, uc?id=<id>, docs.google.com/... and raw ids.
    Raise DriveError on anything else."""
    raise NotImplementedError


def drive_configured(settings: Settings | None = None) -> bool:
    raise NotImplementedError


def select_latest_zip(files: list[dict]) -> dict | None:
    """Pick the newest zip from Drive API file metadata (name ends with .zip,
    not trashed); prefer modifiedTime."""
    raise NotImplementedError


async def fetch_latest(target: DriveTarget, *, settings: Settings | None = None) -> DriveFile:
    """Resolve target -> newest zip (folder: newest zip inside, non-recursive or
    recursive via parents query) -> download bytes (async, behind asyncio.to_thread).

    Raises DriveNotConfiguredError when no credentials; DriveError on API errors;
    refuse files bigger than settings.drive_max_download_bytes.
    """
    raise NotImplementedError
