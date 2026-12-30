"""Tests for the Google Drive client (no network)."""
from __future__ import annotations

import json

import pytest
from googleapiclient.errors import HttpError

import app.drive as drive
from app.config import Settings
from app.drive import (
    DriveError,
    DriveFile,
    DriveNotConfiguredError,
    DriveTarget,
    drive_configured,
    fetch_latest,
    parse_drive_link,
    select_latest_zip,
)


def make_settings(**overrides) -> Settings:
    defaults = {
        "google_service_account_json": "",
        "google_api_key": "test-api-key",
        "drive_max_download_bytes": 1024,
    }
    defaults.update(overrides)
    return Settings(**defaults)


class FakeRequest:
    def __init__(self, result=None, chunks=None, error=None):
        self.result = result
        self.chunks = chunks
        self.error = error

    def execute(self):
        if self.error is not None:
            raise self.error
        return self.result


class FakeFiles:
    def __init__(self, service):
        self.service = service

    def get(self, **kwargs):
        self.service.calls.append(("get", kwargs))
        return FakeRequest(result=self.service.get_meta, error=self.service.get_error)

    def list(self, **kwargs):
        self.service.calls.append(("list", kwargs))
        if self.service.list_error is not None:
            return FakeRequest(error=self.service.list_error)
        pages = self.service.list_pages
        page_token = kwargs.get("pageToken")
        if page_token:
            page = pages[int(page_token.removeprefix("page"))]
        else:
            page = pages[0] if pages else {"files": []}
        return FakeRequest(result=page)

    def get_media(self, **kwargs):
        self.service.media_calls.append(kwargs)
        return FakeRequest(chunks=self.service.chunks)


class FakeService:
    def __init__(self, *, get_meta=None, list_pages=None, chunks=b"", get_error=None, list_error=None):
        self.calls = []
        self.media_calls = []
        self.get_meta = get_meta
        self.list_pages = list_pages or []
        self.chunks = chunks
        self.get_error = get_error
        self.list_error = list_error

    def files(self):
        return FakeFiles(self)


class FakeMediaDownloader:
    instances: list[FakeMediaDownloader] = []

    def __init__(self, fd, request, chunksize=None):
        self.fd = fd
        self.request = request
        self.chunksize = chunksize
        self.chunks = list(request.chunks or [])
        self.index = 0
        FakeMediaDownloader.instances.append(self)

    def next_chunk(self):
        if self.index >= len(self.chunks):
            return None, True
        chunk = self.chunks[self.index]
        self.index += 1
        self.fd.write(chunk)
        return None, self.index >= len(self.chunks)


@pytest.fixture
def fake_download(monkeypatch):
    FakeMediaDownloader.instances.clear()
    monkeypatch.setattr(drive, "MediaIoBaseDownload", FakeMediaDownloader)
    return FakeMediaDownloader


def use_service(monkeypatch, service):
    monkeypatch.setattr(drive, "_build_service", lambda settings: service)


def make_http_error(status: int, message: str, reason: str = "Error") -> HttpError:
    class Resp:
        def __init__(self):
            self.status = status
            self.reason = reason

    content = json.dumps({"error": {"code": status, "message": message}}).encode("utf-8")
    return HttpError(Resp(), content)


# --- parse_drive_link ---------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://drive.google.com/drive/folders/folder_1", DriveTarget("folder", "folder_1")),
        ("https://drive.google.com/drive/folders/folder-1?usp=sharing", DriveTarget("folder", "folder-1")),
        ("  https://drive.google.com/drive/folders/folder1/ \n", DriveTarget("folder", "folder1")),
        ("https://drive.google.com/drive/u/0/folders/folder1", DriveTarget("folder", "folder1")),
        ("https://drive.google.com/drive/u/3/folders/folder1?hl=ru", DriveTarget("folder", "folder1")),
        ("https://drive.google.com/file/d/file_1/view?usp=sharing", DriveTarget("file", "file_1")),
        ("https://drive.google.com/file/d/file-1/view", DriveTarget("file", "file-1")),
        ("https://drive.google.com/file/d/file1", DriveTarget("file", "file1")),
        ("https://drive.google.com/open?id=file_1", DriveTarget("file", "file_1")),
        ("https://drive.google.com/uc?id=file1&export=download", DriveTarget("file", "file1")),
        ("https://drive.google.com/uc?export=download&id=file1", DriveTarget("file", "file1")),
        ("https://docs.google.com/document/d/docid/edit?id=file1", DriveTarget("file", "file1")),
        ("https://docs.google.com/spreadsheets/d/docid/view?id=file1#gid=0", DriveTarget("file", "file1")),
        ("rawId_123-xyz", DriveTarget("file", "rawId_123-xyz")),
        ("  rawId123  ", DriveTarget("file", "rawId123")),
        ("drive.google.com/drive/folders/folder1", DriveTarget("folder", "folder1")),
    ],
)
def test_parse_drive_link_valid(url, expected):
    assert parse_drive_link(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "",
        "   ",
        None,
        123,
        "hello world",
        "not a link",
        "просто текст",
        "https://example.com/drive/folders/folder1",
        "https://drive.google.com.evil.com/drive/folders/folder1",
        "https://drive.google.com/drive/folders/bad$id",
        "https://drive.google.com/file/d/bad id/view",
        "https://drive.google.com/file/d/bad$id/view",
        "https://drive.google.com/drive/my-drive",
        "https://drive.google.com/drive/folders/",
        "https://drive.google.com/drive/folders/abc/extra",
        "https://drive.google.com/open?id=",
        "https://drive.google.com/open?id=bad$id",
        "https://drive.google.com/uc?export=download",
        "https://docs.google.com/document/d/docid/edit",
        "https://docs.google.com/document/d/docid?id=bad$id",
        "ftp://drive.google.com/drive/folders/folder1",
        "abc$def",
        "bad id",
        "https://drive.google.com/",
    ],
)
def test_parse_drive_link_invalid(url):
    with pytest.raises(DriveError):
        parse_drive_link(url)


def test_parse_drive_link_keeps_query_ignored():
    target = parse_drive_link("https://drive.google.com/drive/folders/folder1?usp=sharing&resourcekey=abc")
    assert target == DriveTarget("folder", "folder1")


# --- drive_configured / _build_service ---------------------------------------


def test_drive_configured_false_without_settings():
    assert drive_configured(make_settings(google_api_key="")) is False
    assert drive_configured(make_settings(google_service_account_json="  ", google_api_key="  ")) is False


def test_drive_configured_with_api_key():
    assert drive_configured(make_settings(google_api_key="API-KEY")) is True


def test_drive_configured_with_missing_service_account_file():
    assert (
        drive_configured(
            make_settings(google_service_account_json="/nonexistent/key.json", google_api_key="")
        )
        is False
    )


def test_drive_configured_with_existing_service_account_file(tmp_path):
    key = tmp_path / "key.json"
    key.write_text("{}", encoding="utf-8")
    assert (
        drive_configured(make_settings(google_service_account_json=str(key), google_api_key=""))
        is True
    )


def test_build_service_uses_service_account(monkeypatch, tmp_path):
    key = tmp_path / "key.json"
    key.write_text("{}", encoding="utf-8")
    captured = {}
    fake_credentials = object()

    def fake_from_file(path, scopes=None):
        captured["path"] = path
        captured["scopes"] = scopes
        return fake_credentials

    monkeypatch.setattr(
        drive.service_account.Credentials,
        "from_service_account_file",
        staticmethod(fake_from_file),
    )

    def fake_build(*args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return "service-account-client"

    monkeypatch.setattr(drive, "build", fake_build)

    service = drive._build_service(make_settings(google_service_account_json=str(key)))

    assert service == "service-account-client"
    assert captured["path"] == str(key)
    assert captured["scopes"] == [drive.DRIVE_READONLY_SCOPE]
    assert captured["args"] == ("drive", "v3")
    assert captured["kwargs"] == {"credentials": fake_credentials, "static_discovery": False}


def test_build_service_uses_api_key(monkeypatch):
    captured = {}

    def fake_build(*args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return "api-key-client"

    monkeypatch.setattr(drive, "build", fake_build)

    service = drive._build_service(make_settings(google_api_key="API-KEY"))

    assert service == "api-key-client"
    assert captured["args"] == ("drive", "v3")
    assert captured["kwargs"] == {"developerKey": "API-KEY", "static_discovery": False}


def test_build_service_falls_back_to_api_key_when_path_missing(monkeypatch):
    captured = {}
    monkeypatch.setattr(
        drive, "build", lambda *args, **kwargs: captured.setdefault("kwargs", kwargs) and "api-key-client"
    )
    service = drive._build_service(
        make_settings(google_service_account_json="/nonexistent/key.json", google_api_key="API-KEY")
    )
    assert service == "api-key-client"
    assert captured["kwargs"]["developerKey"] == "API-KEY"


def test_build_service_not_configured():
    with pytest.raises(DriveNotConfiguredError):
        drive._build_service(make_settings(google_api_key=""))


# --- select_latest_zip --------------------------------------------------------


def test_select_latest_zip_empty():
    assert select_latest_zip([]) is None
    assert select_latest_zip([{"id": "a", "name": "notes.txt"}]) is None


def test_select_latest_zip_ignores_trashed_and_non_zip():
    files = [
        {"id": "a", "name": "photo.jpg", "modifiedTime": "2026-05-01T00:00:00Z"},
        {"id": "b", "name": "old.zip", "modifiedTime": "2026-01-01T00:00:00Z"},
        {"id": "c", "name": "trashed.zip", "modifiedTime": "2026-06-01T00:00:00Z", "trashed": True},
        {"id": "d", "name": "newest.ZIP", "modifiedTime": "2026-03-01T00:00:00Z"},
        {"id": "e", "name": "missing-trash-flag.zip", "modifiedTime": "2026-02-01T00:00:00Z"},
    ]
    assert select_latest_zip(files)["id"] == "d"


def test_select_latest_zip_tiebreak_by_id_and_missing_time():
    files = [
        {"id": "b", "name": "same-time.zip", "modifiedTime": "2026-03-01T00:00:00Z"},
        {"id": "a", "name": "same-time.zip", "modifiedTime": "2026-03-01T00:00:00Z"},
    ]
    assert select_latest_zip(files)["id"] == "b"
    no_time = [
        {"id": "a", "name": "one.zip"},
        {"id": "b", "name": "two.zip", "modifiedTime": ""},
    ]
    assert select_latest_zip(no_time)["id"] == "b"


def test_select_latest_zip_handles_bad_entries():
    files = [{"id": "a"}, {"id": "b", "name": None}, "garbage", None]
    assert select_latest_zip(files) is None


def test_select_latest_zip_does_not_mutate_input():
    files = [{"id": "a", "name": "x.zip", "modifiedTime": "2026-01-01T00:00:00Z"}]
    snapshot = json.loads(json.dumps(files))
    select_latest_zip(files)
    assert files == snapshot


# --- _download ----------------------------------------------------------------


def test_download_concatenates_chunks(fake_download):
    service = FakeService(chunks=[b"abc", b"def", b"g"])
    data = drive._download(service, "file1", 100)
    assert data == b"abcdefg"
    assert service.media_calls == [{"fileId": "file1"}]
    assert fake_download.instances[0].chunksize == drive.DOWNLOAD_CHUNK_SIZE


def test_download_unknown_size_over_limit_raises(fake_download):
    service = FakeService(chunks=[b"123456", b"7890"])
    with pytest.raises(DriveError):
        drive._download(service, "file1", 8)
    # Stopped early: did not consume the whole stream.
    assert fake_download.instances[0].index == 2


def test_download_exact_limit_ok(fake_download):
    service = FakeService(chunks=[b"12345", b"67890"])
    assert drive._download(service, "file1", 10) == b"1234567890"


def test_download_empty_file_ok(fake_download):
    service = FakeService(chunks=[])
    assert drive._download(service, "file1", 0) == b""


# --- fetch_latest -------------------------------------------------------------


async def test_fetch_latest_not_configured(monkeypatch):
    def fail(settings):
        raise AssertionError("_build_service must not be called")

    monkeypatch.setattr(drive, "_build_service", fail)
    with pytest.raises(DriveNotConfiguredError):
        await fetch_latest(DriveTarget("file", "file1"), settings=make_settings(google_api_key=""))


async def test_fetch_latest_file_target(monkeypatch, fake_download):
    meta = {
        "id": "file1",
        "name": "export.zip",
        "mimeType": "application/zip",
        "size": "6",
        "md5Checksum": "deadbeef",
        "modifiedTime": "2026-01-01T00:00:00.000Z",
        "trashed": False,
    }
    service = FakeService(get_meta=meta, chunks=[b"abc", b"def"])
    use_service(monkeypatch, service)

    result = await fetch_latest(
        DriveTarget("file", "file1"), settings=make_settings(drive_max_download_bytes=100)
    )

    assert result == DriveFile(
        file_id="file1",
        name="export.zip",
        data=b"abcdef",
        md5="deadbeef",
        modified_time="2026-01-01T00:00:00.000Z",
    )
    assert service.calls[0] == ("get", {"fileId": "file1", "fields": drive.FILE_FIELDS})
    assert service.media_calls == [{"fileId": "file1"}]


async def test_fetch_latest_folder_pages_and_picks_newest_zip(monkeypatch, fake_download):
    pages = [
        {
            "files": [
                {"id": "z1", "name": "old.zip", "modifiedTime": "2026-01-01T00:00:00Z", "trashed": False},
                {"id": "t1", "name": "notes.txt", "modifiedTime": "2026-03-01T00:00:00Z", "trashed": False},
            ],
            "nextPageToken": "page1",
        },
        {
            "files": [
                {"id": "z3", "name": "trashed.zip", "modifiedTime": "2026-04-01T00:00:00Z", "trashed": True},
                {"id": "z2", "name": "newest.ZIP", "modifiedTime": "2026-02-01T00:00:00Z", "trashed": False},
            ],
        },
    ]
    service = FakeService(list_pages=pages, chunks=[b"payload"])
    use_service(monkeypatch, service)

    result = await fetch_latest(
        DriveTarget("folder", "fold1"), settings=make_settings(drive_max_download_bytes=100)
    )

    assert result.file_id == "z2"
    assert result.name == "newest.ZIP"
    assert result.data == b"payload"

    list_calls = [kwargs for name, kwargs in service.calls if name == "list"]
    assert len(list_calls) == 2
    assert list_calls[0] == {
        "q": "'fold1' in parents and trashed = false",
        "fields": drive.LIST_FIELDS,
        "pageSize": 1000,
    }
    assert list_calls[1]["pageToken"] == "page1"
    assert list_calls[1]["q"] == "'fold1' in parents and trashed = false"
    assert service.media_calls == [{"fileId": "z2"}]


async def test_fetch_latest_file_target_with_folder_mime_falls_back_to_folder(monkeypatch, fake_download):
    folder_meta = {"id": "fold1", "name": "Exports", "mimeType": drive.FOLDER_MIME_TYPE}
    pages = [
        {
            "files": [
                {"id": "z1", "name": "export.zip", "modifiedTime": "2026-01-01T00:00:00Z"},
            ]
        }
    ]
    service = FakeService(get_meta=folder_meta, list_pages=pages, chunks=[b"zip-bytes"])
    use_service(monkeypatch, service)

    result = await fetch_latest(DriveTarget("file", "fold1"), settings=make_settings())

    assert result.file_id == "z1"
    assert result.data == b"zip-bytes"
    assert [name for name, _ in service.calls] == ["get", "list"]


async def test_fetch_latest_rejects_non_zip_file(monkeypatch, fake_download):
    meta = {"id": "file1", "name": "photo.jpg", "mimeType": "image/jpeg"}
    service = FakeService(get_meta=meta, chunks=[b"data"])
    use_service(monkeypatch, service)

    with pytest.raises(DriveError, match="zip"):
        await fetch_latest(DriveTarget("file", "file1"), settings=make_settings())
    assert service.media_calls == []


async def test_fetch_latest_rejects_trashed_file(monkeypatch, fake_download):
    meta = {"id": "file1", "name": "export.zip", "trashed": True}
    service = FakeService(get_meta=meta, chunks=[b"data"])
    use_service(monkeypatch, service)

    with pytest.raises(DriveError):
        await fetch_latest(DriveTarget("file", "file1"), settings=make_settings())
    assert service.media_calls == []


async def test_fetch_latest_folder_without_zips(monkeypatch, fake_download):
    pages = [
        {
            "files": [
                {"id": "t1", "name": "notes.txt", "modifiedTime": "2026-01-01T00:00:00Z"},
                {"id": "z1", "name": "deleted.zip", "modifiedTime": "2026-01-01T00:00:00Z", "trashed": True},
            ]
        }
    ]
    service = FakeService(list_pages=pages, chunks=[b"data"])
    use_service(monkeypatch, service)

    with pytest.raises(DriveError, match="В папке на Google Drive нет zip-архивов"):
        await fetch_latest(DriveTarget("folder", "fold1"), settings=make_settings())
    assert service.media_calls == []


async def test_fetch_latest_empty_folder(monkeypatch, fake_download):
    service = FakeService(list_pages=[{"files": []}], chunks=[b"data"])
    use_service(monkeypatch, service)

    with pytest.raises(DriveError, match="В папке на Google Drive нет zip-архивов"):
        await fetch_latest(DriveTarget("folder", "fold1"), settings=make_settings())


async def test_fetch_latest_size_limit_from_metadata(monkeypatch, fake_download):
    meta = {"id": "file1", "name": "big.zip", "size": "2048"}
    service = FakeService(get_meta=meta, chunks=[b"x" * 2048])
    use_service(monkeypatch, service)

    with pytest.raises(DriveError):
        await fetch_latest(
            DriveTarget("file", "file1"), settings=make_settings(drive_max_download_bytes=1024)
        )
    assert service.media_calls == []


async def test_fetch_latest_size_limit_after_download_when_size_unknown(monkeypatch, fake_download):
    meta = {"id": "file1", "name": "big.zip"}  # no size field
    service = FakeService(get_meta=meta, chunks=[b"x" * 600, b"y" * 600])
    use_service(monkeypatch, service)

    with pytest.raises(DriveError):
        await fetch_latest(
            DriveTarget("file", "file1"), settings=make_settings(drive_max_download_bytes=1024)
        )


async def test_fetch_latest_wraps_http_error(monkeypatch, fake_download):
    error = make_http_error(403, "The user does not have sufficient permissions for this file.")
    service = FakeService(get_error=error)
    use_service(monkeypatch, service)

    with pytest.raises(DriveError) as excinfo:
        await fetch_latest(
            DriveTarget("file", "file1"),
            settings=make_settings(google_api_key="SECRET-API-KEY"),
        )

    message = str(excinfo.value)
    assert "403" in message
    assert "sufficient permissions" in message
    assert "SECRET-API-KEY" not in message
    assert "http" not in message.lower()
    assert not isinstance(excinfo.value, DriveNotConfiguredError)


async def test_fetch_latest_wraps_http_error_from_list(monkeypatch, fake_download):
    error = make_http_error(404, "File not found: fold1.", "Not Found")
    service = FakeService(list_error=error)
    use_service(monkeypatch, service)

    with pytest.raises(DriveError) as excinfo:
        await fetch_latest(DriveTarget("folder", "fold1"), settings=make_settings())

    message = str(excinfo.value)
    assert "404" in message
    assert "File not found" in message


async def test_fetch_latest_wraps_http_error_from_media_download(monkeypatch, fake_download):
    meta = {"id": "file1", "name": "export.zip", "size": "10"}

    class FailingDownloader:
        def __init__(self, fd, request, chunksize=None):
            self.request = request

        def next_chunk(self):
            raise make_http_error(403, "The download quota for this file has been exceeded.", "Forbidden")

    monkeypatch.setattr(drive, "MediaIoBaseDownload", FailingDownloader)
    service = FakeService(get_meta=meta)
    use_service(monkeypatch, service)

    with pytest.raises(DriveError) as excinfo:
        await fetch_latest(DriveTarget("file", "file1"), settings=make_settings())

    message = str(excinfo.value)
    assert "403" in message
    assert "download quota" in message


async def test_fetch_latest_http_error_without_json_uses_http_reason(monkeypatch, fake_download):
    class Resp:
        status = 500
        reason = "Internal Server Error"

    error = HttpError(Resp(), b"not json at all")
    service = FakeService(get_error=error)
    use_service(monkeypatch, service)

    with pytest.raises(DriveError) as excinfo:
        await fetch_latest(DriveTarget("file", "file1"), settings=make_settings())

    message = str(excinfo.value)
    assert "500" in message
    assert "Internal Server Error" in message


async def test_fetch_latest_unknown_target_kind(monkeypatch, fake_download):
    service = FakeService()
    use_service(monkeypatch, service)

    with pytest.raises(DriveError):
        await fetch_latest(DriveTarget("weird", "x"), settings=make_settings())
