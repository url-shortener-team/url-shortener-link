# Link Service

Backend сервиса сокращения ссылок. По ТЗ v2.1 Link управляет короткими ссылками, проверяет условия перехода для Redirect Service и собирает статистику.

Каркас запускается на Python 3.14 и FastAPI. Зависимостями управляет uv. На этом этапе доступны `/health` и документация OpenAPI по адресу `/docs`.

## Локальный запуск

Установите [uv](https://docs.astral.sh/uv/getting-started/installation/), затем из корня репозитория выполните:

```sh
uv sync --locked
uv run --locked uvicorn app.main:app --reload
```

Проверка — [localhost:8000/health](http://127.0.0.1:8000/health). В ответе будет `{"status":"ok"}`.

Если нужно задать адрес или порт, скопируйте `.env.example` в `.env` и измените `UVICORN_HOST` или `UVICORN_PORT`. Затем запустите `uv run --locked --env-file .env uvicorn app.main:app --reload`.

## Миграции PostgreSQL

Укажите `LINK_DATABASE_URL` в окружении или в `.env`. Формат — `postgresql+psycopg://user:password@host:5432/url_shortener`. Используйте учётную запись с правом создавать объекты в схеме `links`. Если схема ещё не создана, понадобится право создать её в базе.

```sh
uv run --locked --env-file .env alembic upgrade head
uv run --locked --env-file .env alembic current
```

Начальная миграция создаёт `links.links`, `links.short_code_reservations` и `links.link_visits`. Версии миграций хранятся в `links.alembic_version`. Миграции применяются отдельной командой перед запуском. `alembic downgrade base` удаляет эти три таблицы с данными, оставляя схему и таблицу версий.

## Проверки

```sh
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked pytest
```

Для интеграционного теста задайте `LINK_MIGRATION_TEST_DATABASE_URL` с адресом отдельной чистой тестовой базы PostgreSQL и запустите `uv run --locked pytest tests/test_migrations.py`. Тест применяет миграцию к этой базе. В CI отдельная база поднимается автоматически.

## Docker

```sh
docker build -t url-shortener-link .
docker run --rm -p 127.0.0.1:8000:8000 url-shortener-link
```

Запуск миграции из образа: `docker run --rm --network <сеть-приложения> --env-file .env url-shortener-link alembic upgrade head`. В `LINK_DATABASE_URL` укажите адрес PostgreSQL, доступный из контейнера.
