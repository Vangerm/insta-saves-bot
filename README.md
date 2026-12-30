# insta-saves-bot

Telegram-бот с Mini App, который показывает сохранёнки из Instagram.
Пользователь присылает zip официальной выгрузки Instagram (или указывает
Google Drive-папку/файл, откуда раз в день подтягивается свежий архив) — бот
распаковывает архив, обновляет базу и пересобирает для него HTML-страницу.

## Состав

- `app/bot.py` — aiogram-бот: `/start`, приём zip-документа, ссылка на Google Drive.
- `app/web.py` — FastAPI: выдача личной страницы `/p/<token>`, страница загрузки `/u/<token>`, API.
- `app/parser.py` — разбор zip выгрузки Instagram (старый и новый формат `saved_posts.json`).
- `app/page.py` — сборка данных и standalone HTML страницы (шаблон `app/templates/page_template.html`).
- `app/drive.py` — Google Drive (service account или API-ключ для публичных файлов).
- `app/sync.py` — ежедневный планировщик Drive.
- `app/models.py`, `migrations/` — PostgreSQL (SQLAlchemy 2 + Alembic).

## Разработка

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env  # заполнить
alembic upgrade head
pytest -q
```

Ветвление: версионная ветка `vX.Y.Z` от `dev` → PR в `dev` (CI-тесты) → merge →
PR `dev` → `main` (CI) → merge → тег `vX.Y.Z` → push тега → сборка образа
`ghcr.io/vangerm/insta-saves-bot:vX.Y.Z`.

## Деплой

`/root/app/insta-saves` на хосте CBS (130.17.0.215), docker compose: `db` (postgres:16),
`app` (бот + FastAPI + планировщик), `caddy` (80/443, Let's Encrypt).
