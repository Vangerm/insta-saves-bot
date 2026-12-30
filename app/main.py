"""Entrypoint: aiogram polling + FastAPI (uvicorn) + daily Drive scheduler."""
from __future__ import annotations

import asyncio
import logging
import signal

import uvicorn
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

from . import services, sync, web
from .bot import router, setup_bot_commands
from .config import get_settings

log = logging.getLogger(__name__)


def _configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)


async def run() -> None:
    _configure_logging()
    settings = get_settings()
    if not settings.bot_token:
        raise SystemExit("BOT_TOKEN is required")

    stop_event = asyncio.Event()

    bot = Bot(settings.bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dispatcher = Dispatcher()
    dispatcher.include_router(router)
    await setup_bot_commands(bot)

    server = uvicorn.Server(
        uvicorn.Config(
            web.app,
            host=settings.web_host,
            port=settings.web_port,
            log_level="info",
            access_log=False,
        )
    )

    async def run_web() -> None:
        await server.serve()

    async def run_scheduler() -> None:
        await sync.scheduler_loop(
            stop_event,
            hour=settings.drive_sync_hour,
            tz=settings.drive_sync_tz,
            runner=services.sync_all_drive_sources,
        )

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:  # pragma: no cover
            pass

    log.info("Starting insta-saves bot (web on %s:%s)", settings.web_host, settings.web_port)
    tasks = [
        asyncio.create_task(run_web(), name="web"),
        asyncio.create_task(dispatcher.start_polling(bot, handle_signals=False), name="bot"),
    ]
    if settings.drive_enabled:
        tasks.append(asyncio.create_task(run_scheduler(), name="scheduler"))

    await stop_event.wait()
    log.info("Stopping…")
    server.should_exit = True
    try:
        await dispatcher.stop_polling()
    except Exception:  # noqa: BLE001
        pass
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await bot.session.close()


def main() -> None:
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
