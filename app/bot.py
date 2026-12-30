"""Telegram bot (aiogram 3, long polling)."""
from __future__ import annotations

import asyncio
import html
import io
import logging
import re

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MenuButtonWebApp,
    Message,
    WebAppInfo,
)
from sqlalchemy import func, select

from . import repo, services
from .config import get_settings
from .db import get_session_factory
from .models import Item, Page, Source
from .services import DriveSetupError, IngestError

log = logging.getLogger(__name__)
router = Router(name="insta-saves")

DRIVE_RE = re.compile(r"https?://(?:drive|docs)\.google\.com/\S+", re.IGNORECASE)


def _keyboard(page_url: str, upload_url: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📌 Открыть мои сохранёнки", web_app=WebAppInfo(url=page_url))],
            [InlineKeyboardButton(text="⬆️ Загрузить архив / Google Drive", web_app=WebAppInfo(url=upload_url))],
        ]
    )


async def _allowed(message: Message) -> bool:
    settings = get_settings()
    user = message.from_user
    if user and settings.is_allowed(user.id):
        return True
    if message.chat.type == "private":
        await message.answer("🔒 Доступ к этому боту ограничен.")
    return False


async def _set_menu(bot: Bot, telegram_id: int, page_url: str) -> None:
    try:
        await bot.set_chat_menu_button(
            chat_id=telegram_id,
            menu_button=MenuButtonWebApp(text="Сохранёнки", web_app=WebAppInfo(url=page_url)),
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("set_chat_menu_button failed for %s: %s", telegram_id, exc)


async def _send_page(message: Message, text: str, user) -> None:
    settings = get_settings()
    page_url = services.page_url(user, settings)
    upload_url = services.upload_url(user, settings)
    await message.answer(text, reply_markup=_keyboard(page_url, upload_url), disable_web_page_preview=True)


async def _ensure_user(message: Message):
    tg = message.from_user
    async with get_session_factory()() as session:
        user = await repo.ensure_user(session, tg.id, tg.username, tg.first_name)
        if user.username != tg.username or user.first_name != tg.first_name:
            user = await repo.update_user_profile(session, user, tg.username, tg.first_name)
        return user


@router.message(CommandStart())
async def cmd_start(message: Message, bot: Bot):
    if not await _allowed(message):
        return
    user = await _ensure_user(message)
    settings = get_settings()
    await _set_menu(bot, user.telegram_id, services.page_url(user, settings))
    async with get_session_factory()() as session:
        count = (
            await session.execute(select(func.count()).select_from(Item).where(Item.user_id == user.id))
        ).scalar_one()
    if count:
        text = (
            f"Привет! 👋\n\nВ вашей библиотеке <b>{count}</b> сохранёнок.\n"
            "Откройте страницу кнопкой ниже, загрузите новый zip-архив или укажите папку Google Drive — "
            "я буду подтягивать из неё данные раз в день."
        )
    else:
        text = (
            "Привет! 👋\n\nЯ собираю красивую страницу из ваших сохранёнок Instagram.\n\n"
            "1. Скачайте выгрузку Instagram (Saved / Сохранённое) — zip-архив.\n"
            "2. Пришлите архив сюда или откройте «Загрузить архив» и перетащите zip.\n"
            "3. Или вставьте ссылку на Google Drive — раз в день буду проверять её сам.\n\n"
            "После обработки появится кнопка «Открыть мои сохранёнки»."
        )
    await _send_page(message, text, user)


@router.message(Command("page"))
async def cmd_page(message: Message, bot: Bot):
    if not await _allowed(message):
        return
    user = await _ensure_user(message)
    settings = get_settings()
    await _set_menu(bot, user.telegram_id, services.page_url(user, settings))
    await _send_page(message, "Ваша страница сохранёнок готова 👇", user)


@router.message(Command("upload"))
async def cmd_upload(message: Message):
    if not await _allowed(message):
        return
    user = await _ensure_user(message)
    settings = get_settings()
    await message.answer(
        "Страница загрузки: zip-архив можно перетащить (лимит "
        f"{settings.max_zip_bytes // (1024 * 1024)} МБ) или указать ссылку Google Drive.",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="⬆️ Открыть загрузку", web_app=WebAppInfo(url=services.upload_url(user, settings)))]
            ]
        ),
    )


@router.message(Command("status"))
async def cmd_status(message: Message):
    if not await _allowed(message):
        return
    user = await _ensure_user(message)
    async with get_session_factory()() as session:
        count = (
            await session.execute(select(func.count()).select_from(Item).where(Item.user_id == user.id))
        ).scalar_one()
        page = await session.get(Page, user.id)
        drive = await services.drive_status(session, user.id)
        latest = (
            await session.execute(
                select(Source).where(Source.user_id == user.id).order_by(Source.created_at.desc()).limit(1)
            )
        ).scalars().first()
    lines = [f"📊 <b>Статус</b>", f"Сохранёнок: <b>{count}</b>"]
    if page is not None:
        lines.append(f"Страница: версия {page.version}, обновлена {page.updated_at:%d.%m.%Y %H:%M} UTC")
    if latest is not None:
        kind = {"zip_upload": "zip-загрузка", "drive_zip": "Google Drive", "seed": "стартовая"}.get(latest.kind, latest.kind)
        lines.append(f"Последний импорт: {kind}, {latest.status}, {latest.item_count} шт.")
        if latest.error:
            lines.append(f"Ошибка импорта: <code>{html.escape(latest.error[:200])}</code>")
    if drive.get("configured"):
        lines.append(f"Google Drive: {drive.get('status')}" + (f" — {html.escape(drive['error'][:200])}" if drive.get("error") else ""))
        if drive.get("last_synced_at"):
            lines.append(f"Синхронизация: {drive['last_synced_at'][:16].replace('T', ' ')}")
    else:
        lines.append("Google Drive: не подключён")
    await _send_page(message, "\n".join(lines), user)


@router.message(Command("sync"))
async def cmd_sync(message: Message):
    if not await _allowed(message):
        return
    user = await _ensure_user(message)
    async with get_session_factory()() as session:
        source = await repo.get_drive_source(session, user.id)
    if source is None:
        await message.answer("Google Drive ещё не подключён. Пришлите ссылку на файл или папку с zip-архивом.")
        return
    await message.answer("🔄 Проверяю Google Drive…")
    result = await services.sync_drive_for_user(user.id)
    if result.get("error"):
        await message.answer(f"⚠️ {html.escape(str(result['error']))}")
    elif result.get("changed"):
        await _send_page(
            message,
            f"✅ Страница обновлена: {result.get('total', 0)} сохранёнок "
            f"(новых {result.get('created', 0)}, изменено {result.get('updated', 0)}).",
            user,
        )
    else:
        await message.answer("Изменений на Google Drive нет — страница актуальна.")


@router.message(F.document)
async def on_document(message: Message, bot: Bot):
    if not await _allowed(message):
        return
    document = message.document
    settings = get_settings()
    name = document.file_name or "export.zip"
    if not name.lower().endswith(".zip"):
        await message.answer("Нужен zip-архив официальной выгрузки Instagram (.zip).")
        return
    if document.file_size and document.file_size > settings.max_zip_bytes:
        await message.answer(
            f"Архив {document.file_size // (1024 * 1024)} МБ больше лимита "
            f"{settings.max_zip_bytes // (1024 * 1024)} МБ. Загрузите его через страницу загрузки — там лимит тот же, "
            "либо уменьшите архив."
        )
        return
    user = await _ensure_user(message)
    progress = await message.answer("📥 Скачиваю и разбираю архив…")
    buffer = io.BytesIO()
    try:
        await bot.download(document, destination=buffer)
    except Exception as exc:  # noqa: BLE001
        log.warning("download failed: %s", exc)
        await progress.edit_text("❌ Не удалось скачать файл из Telegram. Попробуйте ещё раз или через страницу загрузки.")
        return
    data = buffer.getvalue()
    if len(data) > settings.max_zip_bytes:
        await progress.edit_text("❌ Архив превышает лимит. Загрузите через страницу загрузки.")
        return
    async with get_session_factory()() as session:
        try:
            result = await services.ingest_zip(session, user, data, name, kind="zip_upload")
        except IngestError as exc:
            await progress.edit_text(f"❌ {html.escape(str(exc))}")
            return
    await progress.edit_text(
        f"✅ Готово: {result['total']} сохранёнок (новых {result['created']}, обновлено {result['updated']}). "
        "Страница пересобрана."
    )
    await _send_page(message, "Откройте обновлённую страницу 👇", user)


@router.message(F.text)
async def on_text(message: Message):
    if not message.text or message.text.startswith("/"):
        return
    if not await _allowed(message):
        return
    match = DRIVE_RE.search(message.text)
    if not match:
        await message.answer(
            "Пришлите zip-архив сохранёнок или ссылку Google Drive на файл/папку с архивом.\n"
            "Команды: /start, /page, /upload, /status, /sync"
        )
        return
    user = await _ensure_user(message)
    async with get_session_factory()() as session:
        try:
            source = await services.set_drive_link(session, user, match.group(0))
        except DriveSetupError as exc:
            await message.answer(f"❌ {html.escape(str(exc))}")
            return
    await message.answer(
        f"📁 Ссылка сохранена ({'папка' if source.kind == 'folder' else 'файл'}). "
        "Раз в день буду проверять её и обновлять страницу. Проверяю сейчас…"
    )
    result = await services.sync_drive_for_user(user.id)
    if result.get("error"):
        await message.answer(f"⚠️ {html.escape(str(result['error']))}")
    elif result.get("changed"):
        await _send_page(
            message,
            f"✅ Первая синхронизация: {result.get('total', 0)} сохранёнок, страница собрана.",
            user,
        )
    else:
        await message.answer("Изменений пока нет — страница останется прежней.")


async def setup_bot_commands(bot: Bot) -> None:
    await bot.set_my_commands(
        [
            BotCommand(command="start", description="Главное меню"),
            BotCommand(command="page", description="Открыть мои сохранёнки"),
            BotCommand(command="upload", description="Загрузить архив / Drive"),
            BotCommand(command="status", description="Статус библиотеки"),
            BotCommand(command="sync", description="Проверить Google Drive сейчас"),
        ]
    )
