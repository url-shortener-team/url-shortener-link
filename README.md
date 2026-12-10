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

## Проверки

```sh
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked pytest
```

## Docker

```sh
docker build -t url-shortener-link .
docker run --rm -p 127.0.0.1:8000:8000 url-shortener-link
```
