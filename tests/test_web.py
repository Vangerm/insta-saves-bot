"""HTTP tests for the FastAPI app (personal page, upload page, upload API)."""
from __future__ import annotations

import io
import json
import zipfile

import httpx
import pytest

from app import repo, services
from app.db import get_session
from app.web import app

pytestmark = pytest.mark.asyncio

POSTS = [
    {
        "timestamp": 1790000000,
        "media": [],
        "label_values": [
            {"label": "URL", "value": "https://www.instagram.com/reel/WEB111/"},
            {"label": "Caption", "value": "Веб-рецепт #web"},
            {"label": "Owner", "value": "web_author"},
        ],
    }
]


def make_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("your_instagram_activity/saved/saved_posts.json", json.dumps(POSTS))
    return buf.getvalue()


@pytest.fixture
async def client(session):
    async def override():
        yield session

    app.dependency_overrides[get_session] = override
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http_client:
        yield http_client
    app.dependency_overrides.clear()


async def test_health_and_home(client):
    assert (await client.get("/health")).json()["status"] == "ok"
    home = await client.get("/")
    assert home.status_code == 200 and "Insta_saves_viev_bot" in home.text
    assert (await client.get("/p/does-not-exist")).status_code == 404
    assert (await client.get("/u/does-not-exist")).status_code == 404


async def test_upload_page_flow(client, session):
    user = await repo.ensure_user(session, 2001, "webuser", "Web")
    token = user.page_token

    upload_page = await client.get(f"/u/{token}")
    assert upload_page.status_code == 200
    assert "Google Drive" in upload_page.text

    status = (await client.get(f"/api/u/{token}/status")).json()
    assert status["items_count"] == 0 and status["page_version"] == 0
    assert status["drive"] == {"configured": False}

    response = await client.post(
        f"/api/u/{token}/upload",
        files={"file": ("export.zip", make_zip(), "application/zip")},
    )
    assert response.status_code == 200, response.text
    assert response.json()["total"] == 1

    page = await client.get(f"/p/{token}")
    assert page.status_code == 200
    assert "Веб-рецепт" in page.text
    assert "__DATA_JSON__" not in page.text

    status = (await client.get(f"/api/u/{token}/status")).json()
    assert status["items_count"] == 1
    assert status["page_version"] == 1
    assert status["sources"][0]["status"] == "done"

    bad = await client.post(
        f"/api/u/{token}/upload",
        files={"file": ("broken.zip", b"not-a-zip", "application/zip")},
    )
    assert bad.status_code == 400
    assert "detail" in bad.json()


async def test_drive_endpoints(client, session, monkeypatch):
    user = await repo.ensure_user(session, 2002)
    token = user.page_token
    scheduled: list[int] = []
    monkeypatch.setattr(services, "schedule_drive_sync", lambda user_id: scheduled.append(user_id))

    no_source = await client.post(f"/api/u/{token}/drive/sync")
    assert no_source.status_code == 400

    created = await client.post(
        f"/api/u/{token}/drive",
        json={"url": "https://drive.google.com/drive/folders/AbC123_folder"},
    )
    assert created.status_code == 200, created.text
    assert created.json()["kind"] == "folder"
    assert scheduled == [user.id]

    status = (await client.get(f"/api/u/{token}/status")).json()
    assert status["drive"]["configured"] is True
    assert status["drive"]["kind"] == "folder"

    bad = await client.post(f"/api/u/{token}/drive", json={"url": "https://example.com/nope"})
    assert bad.status_code == 400

    queued = await client.post(f"/api/u/{token}/drive/sync")
    assert queued.status_code == 200
    assert len(scheduled) == 2

    removed = await client.delete(f"/api/u/{token}/drive")
    assert removed.json() == {"ok": True, "removed": True}
    status = (await client.get(f"/api/u/{token}/status")).json()
    assert status["drive"] == {"configured": False}
