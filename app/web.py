"""FastAPI web app: personal pages, upload page and JSON API."""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, File, HTTPException, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from . import drive as drive_client
from . import repo, services
from .config import get_settings
from .db import dispose_engine, get_session
from .models import Item, Page, Source, User
from .services import DriveSetupError, IngestError

log = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    await dispose_engine()


app = FastAPI(title="insta-saves", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)


async def _user_by_token(session: AsyncSession, token: str) -> User:
    user = await repo.get_user_by_token(session, token)
    if user is None:
        raise HTTPException(status_code=404, detail="Страница не найдена")
    return user


@app.get("/health")
async def health():
    return {"status": "ok", "drive": drive_client.drive_configured()}


@app.get("/", response_class=HTMLResponse)
async def index():
    return HTMLResponse(
        """<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Insta-saves</title>
<style>body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;margin:0;
min-height:100vh;display:flex;align-items:center;justify-content:center;background:#0d0e15;color:#f4f4f8}
.box{max-width:420px;padding:36px 28px;text-align:center}h1{margin:0 0 12px;font-size:28px}
p{color:#a2a2b5;line-height:1.5;margin:0 0 22px}a.btn{display:inline-block;padding:13px 22px;border-radius:12px;
background:linear-gradient(135deg,#f9ce34,#ee2a7b 48%,#6228d7);color:#fff;text-decoration:none;font-weight:600}
.emoji{font-size:44px;margin-bottom:10px}</style></head><body><div class="box">
<div class="emoji">📌</div><h1>Insta-saves</h1>
<p>Личные сохранёнки из Instagram: загрузите zip-архив выгрузки или укажите папку Google Drive — страница соберётся сама.</p>
<a class="btn" href="https://t.me/Insta_saves_viev_bot">Открыть бота в Telegram</a>
</div></body></html>"""
    )


@app.get("/p/{token}", response_class=HTMLResponse)
async def page_view(token: str, session: AsyncSession = Depends(get_session)):
    found = await repo.get_page_by_token(session, token)
    if found is None:
        raise HTTPException(status_code=404, detail="Страница ещё не собрана")
    _user, page = found
    return HTMLResponse(
        page.html,
        headers={
            "Cache-Control": "no-store",
            "X-Robots-Tag": "noindex, nofollow",
        },
    )


@app.get("/u/{token}", response_class=HTMLResponse)
async def upload_page(token: str, session: AsyncSession = Depends(get_session)):
    await _user_by_token(session, token)
    html = get_settings().upload_template_path.read_text(encoding="utf-8")
    return HTMLResponse(html, headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"})


@app.get("/api/u/{token}/status")
async def upload_status(token: str, session: AsyncSession = Depends(get_session)):
    user = await _user_by_token(session, token)
    items_count = (
        await session.execute(select(func.count()).select_from(Item).where(Item.user_id == user.id))
    ).scalar_one()
    page = await session.get(Page, user.id)
    sources = (
        await session.execute(
            select(Source).where(Source.user_id == user.id).order_by(Source.created_at.desc()).limit(5)
        )
    ).scalars().all()
    return {
        "page_url": f"/p/{token}",
        "items_count": int(items_count),
        "page_version": page.version if page else 0,
        "page_updated_at": page.updated_at.isoformat() if page and page.updated_at else None,
        "drive": await services.drive_status(session, user.id),
        "sources": [
            {
                "kind": s.kind,
                "status": s.status,
                "original_name": s.original_name,
                "item_count": s.item_count,
                "error": s.error,
                "created_at": s.created_at.isoformat() if s.created_at else None,
            }
            for s in sources
        ],
        "limits": {
            "max_zip_mb": get_settings().max_zip_bytes // (1024 * 1024),
        },
    }


@app.post("/api/u/{token}/upload")
async def upload_zip(
    token: str,
    file: UploadFile = File(...),
    session: AsyncSession = Depends(get_session),
):
    user = await _user_by_token(session, token)
    settings = get_settings()
    limit = settings.max_zip_bytes
    chunks: list[bytes] = []
    size = 0
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        size += len(chunk)
        if size > limit:
            raise HTTPException(
                status_code=413,
                detail=f"Архив больше лимита {limit // (1024 * 1024)} МБ",
            )
        chunks.append(chunk)
    data = b"".join(chunks)
    if not data:
        raise HTTPException(status_code=400, detail="Пустой файл")
    try:
        result = await services.ingest_zip(session, user, data, file.filename or "export.zip")
    except IngestError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return JSONResponse(result)


class DriveLinkIn(BaseModel):
    url: str


@app.post("/api/u/{token}/drive")
async def set_drive(token: str, body: DriveLinkIn, session: AsyncSession = Depends(get_session)):
    user = await _user_by_token(session, token)
    try:
        source = await services.set_drive_link(session, user, body.url)
    except DriveSetupError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    services.schedule_drive_sync(user.id)
    return {"ok": True, "kind": source.kind, "file_id": source.file_id, "status": source.status}


@app.post("/api/u/{token}/drive/sync")
async def sync_drive(token: str, session: AsyncSession = Depends(get_session)):
    user = await _user_by_token(session, token)
    source = await repo.get_drive_source(session, user.id)
    if source is None:
        raise HTTPException(status_code=400, detail="Сначала укажите ссылку на Google Drive")
    services.schedule_drive_sync(user.id)
    return {"ok": True, "queued": True}


@app.delete("/api/u/{token}/drive")
async def delete_drive(token: str, session: AsyncSession = Depends(get_session)):
    user = await _user_by_token(session, token)
    removed = await repo.delete_drive_source(session, user.id)
    return {"ok": True, "removed": removed}
