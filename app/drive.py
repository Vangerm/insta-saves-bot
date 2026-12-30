"""Google Drive client (service account or API key).

Implemented by the drive workstream.
"""
from __future__ import annotations

import asyncio
import io
import json
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from google.auth.exceptions import GoogleAuthError
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaIoBaseDownload

from .config import Settings, get_settings

DRIVE_READONLY_SCOPE = "https://www.googleapis.com/auth/drive.readonly"
FOLDER_MIME_TYPE = "application/vnd.google-apps.folder"
FILE_FIELDS = "id,name,mimeType,size,md5Checksum,modifiedTime,trashed"
LIST_FIELDS = "nextPageToken, files(id,name,mimeType,size,md5Checksum,modifiedTime,trashed)"
DOWNLOAD_CHUNK_SIZE = 1024 * 1024
MAX_REASON_LENGTH = 200

_DRIVE_HOSTS = frozenset({"drive.google.com", "docs.google.com"})
_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_FOLDER_PATH_RE = re.compile(r"^/drive/(?:u/\d+/)?folders/([^/]+)/?$")
_FILE_PATH_RE = re.compile(r"^/file/d/([^/]+)(?:/.*)?$")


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


def _validate_id(raw: str | None) -> str | None:
    if raw is None:
        return None
    candidate = raw.strip()
    if not candidate or not _ID_RE.fullmatch(candidate):
        return None
    return candidate


def parse_drive_link(url: str) -> DriveTarget:
    """Parse https://drive.google.com/drive/folders/<id>, /file/d/<id>/view,
    open?id=<id>, uc?id=<id>, docs.google.com/... and raw ids.
    Raise DriveError on anything else."""
    if not isinstance(url, str):
        raise DriveError("Ссылка на Google Drive должна быть строкой")
    text = url.strip()
    if not text:
        raise DriveError("Пустая ссылка на Google Drive")

    # A raw file id (no slashes / spaces / URL punctuation).
    if _ID_RE.fullmatch(text):
        return DriveTarget(kind="file", id=text)

    candidate = text
    if "://" not in candidate:
        lowered = candidate.lower()
        if lowered.startswith("drive.google.com/") or lowered.startswith("docs.google.com/"):
            candidate = "https://" + candidate
        else:
            raise DriveError("Некорректная ссылка на Google Drive")

    parsed = urlparse(candidate)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in {"http", "https"} or host not in _DRIVE_HOSTS:
        raise DriveError("Ссылка не ведёт на Google Drive")

    path = parsed.path or ""
    query_id = (parse_qs(parsed.query).get("id") or [None])[0]

    if host == "drive.google.com":
        match = _FOLDER_PATH_RE.match(path)
        if match:
            folder_id = _validate_id(match.group(1))
            if folder_id is None:
                raise DriveError("Некорректный идентификатор папки в ссылке Google Drive")
            return DriveTarget(kind="folder", id=folder_id)

        match = _FILE_PATH_RE.match(path)
        if match:
            file_id = _validate_id(match.group(1))
            if file_id is None:
                raise DriveError("Некорректный идентификатор файла в ссылке Google Drive")
            return DriveTarget(kind="file", id=file_id)

        if path in {"/open", "/uc", "/open/", "/uc/"}:
            file_id = _validate_id(query_id)
            if file_id is None:
                raise DriveError("Некорректный идентификатор файла в ссылке Google Drive")
            return DriveTarget(kind="file", id=file_id)

        raise DriveError("Не удалось распознать ссылку на Google Drive")

    # docs.google.com/...: documents, spreadsheets, etc. — always ?id=<id>.
    file_id = _validate_id(query_id)
    if file_id is None:
        raise DriveError("В ссылке Google Docs нет корректного параметра id")
    return DriveTarget(kind="file", id=file_id)


def drive_configured(settings: Settings | None = None) -> bool:
    settings = settings or get_settings()
    key_path = (settings.google_service_account_json or "").strip()
    if key_path and Path(key_path).expanduser().is_file():
        return True
    return bool((settings.google_api_key or "").strip())


def _service_account_path(settings: Settings) -> Path | None:
    key_path = (settings.google_service_account_json or "").strip()
    if not key_path:
        return None
    path = Path(key_path).expanduser()
    if path.is_file():
        return path
    return None


def _build_service(settings: Settings):
    """Build the Drive v3 API client from settings (never called by tests)."""
    key_path = _service_account_path(settings)
    if key_path is not None:
        credentials = service_account.Credentials.from_service_account_file(
            str(key_path), scopes=[DRIVE_READONLY_SCOPE]
        )
        return build("drive", "v3", credentials=credentials, static_discovery=False)

    api_key = (settings.google_api_key or "").strip()
    if api_key:
        return build("drive", "v3", developerKey=api_key, static_discovery=False)

    raise DriveNotConfiguredError(
        "Google Drive не настроен: укажите путь к ключу сервисного аккаунта или API-ключ"
    )


def select_latest_zip(files: list[dict]) -> dict | None:
    """Pick the newest zip from Drive API file metadata (name ends with .zip,
    not trashed); prefer modifiedTime."""
    zips: list[dict] = []
    for item in files or []:
        if not isinstance(item, dict):
            continue
        if item.get("trashed"):
            continue
        name = item.get("name")
        if not isinstance(name, str) or not name.lower().endswith(".zip"):
            continue
        zips.append(item)
    if not zips:
        return None
    return max(zips, key=lambda item: (item.get("modifiedTime") or "", item.get("id") or ""))


def _escape_query_value(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


def _describe_http_error(exc: HttpError) -> str:
    """Short human-readable API error: status + reason, never URLs/tokens."""
    status = None
    resp = getattr(exc, "resp", None)
    if resp is not None:
        status = getattr(resp, "status", None)
    if status is None:
        status = getattr(exc, "status_code", None)

    reason = ""
    content = getattr(exc, "content", None)
    if content:
        try:
            payload = json.loads(content.decode("utf-8") if isinstance(content, bytes) else content)
            error = payload.get("error") if isinstance(payload, dict) else None
            if isinstance(error, dict):
                reason = error.get("message") or ""
                if not reason:
                    errors = error.get("errors") or []
                    if errors and isinstance(errors[0], dict):
                        reason = errors[0].get("reason") or ""
                if not reason:
                    reason = error.get("status") or ""
            elif isinstance(error, str):
                reason = error
        except (ValueError, TypeError, AttributeError):
            reason = ""

    if not reason:
        reason = getattr(exc, "reason", "") or ""
    reason = " ".join(str(reason).split())
    if len(reason) > MAX_REASON_LENGTH:
        reason = reason[: MAX_REASON_LENGTH - 3] + "..."

    parts: list[str] = []
    if status is not None:
        parts.append(str(status))
    if reason:
        parts.append(reason)
    detail = ": ".join(parts) if parts else "неизвестная ошибка"
    return f"Ошибка Google Drive API ({detail})"


def _too_large_error(limit: int) -> DriveError:
    return DriveError(f"Архив на Google Drive больше допустимого размера ({limit} байт)")


def _check_size(meta: dict, limit: int) -> None:
    raw_size = meta.get("size")
    if raw_size is None or raw_size == "":
        return
    try:
        size = int(raw_size)
    except (TypeError, ValueError):
        return
    if size > limit:
        raise DriveError(
            f"Архив на Google Drive больше допустимого размера ({size} > {limit} байт)"
        )


def _download(service, file_id: str, limit: int) -> bytes:
    """Download the file into memory in chunks, enforcing the size limit."""
    request = service.files().get_media(fileId=file_id)
    buffer = io.BytesIO()
    downloader = MediaIoBaseDownload(buffer, request, chunksize=DOWNLOAD_CHUNK_SIZE)
    done = False
    while not done:
        _, done = downloader.next_chunk()
        if buffer.tell() > limit:
            raise _too_large_error(limit)
    data = buffer.getvalue()
    if len(data) > limit:
        raise _too_large_error(limit)
    return data


def _find_latest_zip(service, folder_id: str) -> dict:
    escaped_id = _escape_query_value(folder_id)
    files: list[dict] = []
    page_token: str | None = None
    while True:
        params: dict = {
            "q": f"'{escaped_id}' in parents and trashed = false",
            "fields": LIST_FIELDS,
            "pageSize": 1000,
        }
        if page_token:
            params["pageToken"] = page_token
        response = service.files().list(**params).execute() or {}
        files.extend(response.get("files") or [])
        page_token = response.get("nextPageToken")
        if not page_token:
            break

    latest = select_latest_zip(files)
    if latest is None:
        raise DriveError("В папке на Google Drive нет zip-архивов")
    return latest


def _fetch_latest_sync(target: DriveTarget, settings: Settings) -> DriveFile:
    service = _build_service(settings)
    limit = int(settings.drive_max_download_bytes)

    if target.kind == "folder":
        meta = _find_latest_zip(service, target.id)
    elif target.kind == "file":
        meta = (
            service.files()
            .get(fileId=target.id, fields=FILE_FIELDS)
            .execute()
            or {}
        )
        if meta.get("mimeType") == FOLDER_MIME_TYPE:
            meta = _find_latest_zip(service, meta.get("id") or target.id)
        else:
            if meta.get("trashed"):
                raise DriveError("Файл на Google Drive удалён")
            name = meta.get("name") or ""
            if not name.lower().endswith(".zip"):
                raise DriveError("Файл на Google Drive не является zip-архивом")
    else:
        raise DriveError("Неизвестный тип ссылки Google Drive")

    _check_size(meta, limit)
    file_id = meta.get("id") or target.id
    data = _download(service, file_id, limit)
    return DriveFile(
        file_id=file_id,
        name=meta.get("name") or "",
        data=data,
        md5=meta.get("md5Checksum"),
        modified_time=meta.get("modifiedTime"),
    )


def _run_fetch(target: DriveTarget, settings: Settings) -> DriveFile:
    try:
        return _fetch_latest_sync(target, settings)
    except DriveError:
        raise
    except HttpError as exc:
        raise DriveError(_describe_http_error(exc)) from None
    except GoogleAuthError:
        raise DriveError(
            "Не удалось авторизоваться в Google Drive: проверьте ключ сервисного аккаунта"
        ) from None
    except (OSError, ValueError):
        raise DriveError(
            "Не удалось подключиться к Google Drive: проверьте сеть и параметры доступа"
        ) from None


async def fetch_latest(target: DriveTarget, *, settings: Settings | None = None) -> DriveFile:
    """Resolve target -> newest zip (folder: newest zip inside, non-recursive or
    recursive via parents query) -> download bytes (async, behind asyncio.to_thread).

    Raises DriveNotConfiguredError when no credentials; DriveError on API errors;
    refuse files bigger than settings.drive_max_download_bytes.
    """
    settings = settings or get_settings()
    if not drive_configured(settings):
        raise DriveNotConfiguredError(
            "Google Drive не настроен: укажите путь к ключу сервисного аккаунта или API-ключ"
        )
    return await asyncio.to_thread(_run_fetch, target, settings)
