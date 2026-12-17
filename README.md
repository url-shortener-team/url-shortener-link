# Link Service

Backend сервиса сокращения ссылок. По ТЗ v2.1 Link управляет короткими ссылками, проверяет условия перехода для Redirect Service и собирает статистику.

Приложение запускается на Python 3.14 и FastAPI. Зависимостями управляет uv. Проверка доступности — `/health`, документация OpenAPI — `/docs`.

## API управления ссылками

### Авторизация

Для каждого запроса к `/api/v1/links` передайте один из двух заголовков. В Swagger UI (`/docs`) выберите один способ через Authorize.

- `Authorization: Bearer <access_token>` — Link локально проверяет RS256, подпись, пользователя (`sub` в формате UUID), издателя, аудиторию и время действия (`iat`, `exp`).
- `X-API-Key: usk_...` — Link отправляет ключ в теле `POST /internal/api-keys/verify` в Auth. Проверка выполняется при каждом запросе, поэтому отзыв действует сразу.

Права одинаковы. Владелец определяется по проверенному JWT или ответу Auth. Отсутствующие, повторные, одновременно переданные или неверные учётные данные дают `401 unauthorized`. Auth возвращает 401 также при неверном служебном токене. При недоступности Auth, неожиданном ответе или отсутствии нужной конфигурации Link возвращает `503 auth_unavailable`. Тайм-аут сетевых операций — 2 секунды. JWT не зависит от доступности Auth.

Скопируйте `.env.example` в `.env` и заполните параметры для используемых способов входа.

| Переменная | Значение |
|---|---|
| `JWT_PUBLIC_KEY` | Публичный RSA-ключ Auth в PEM, от 2048 бит. Переносы строк можно записать как `\n`. Закрытый ключ остаётся в Auth. |
| `JWT_ISSUER`, `JWT_AUDIENCE` | Совпадают с Auth. По умолчанию `url-shortener-auth` и `url-shortener-api`. |
| `AUTH_SERVICE_URL` | Внутренний адрес Auth без пути, например `http://auth-service:8000`. Для запуска на хосте укажите адрес и порт Auth на хосте. |
| `INTERNAL_SERVICE_TOKEN` | Общий секрет Auth и Link для вызова verify. Не передавайте его в браузер. |

Для запуска после миграций используйте `uv run --locked --env-file .env uvicorn app.main:app --reload`. Для Docker передайте `--env-file .env` и сеть с Auth и PostgreSQL. Проверка `/health` доступна без авторизации.

### Операции владельца

| Метод | Путь | Результат |
|---|---|---|
| POST | /api/v1/links | 201, карточка |
| GET | /api/v1/links | 200, массив своих ссылок от новых к старым |
| GET | /api/v1/links/{id} | 200, карточка |
| GET | /api/v1/links/{id}/analytics | 200, число переходов и статистика по дням |
| PATCH | /api/v1/links/{id} | 200, обновлённая карточка |
| POST | /api/v1/links/{id}/revoke | 200, повторный отзыв сохраняет дату первого |
| DELETE | /api/v1/links/{id} | 204, без тела |

Пример создания ссылки

```json
{"original_url":"https://example.com/docs","short_code":"Docs123","title":"Справка","ttl_seconds":86400,"max_uses":100}
```

Обязателен только абсолютный HTTP(S) URL. Без `short_code` генерируются 8 случайных букв и цифр. Ручной код содержит 3–32 латинских буквы или цифры с учётом регистра. Код остаётся за первым владельцем даже после удаления. Занятый код даёт `409 short_code_conflict`. Чужая или отсутствующая ссылка даёт `404 link_not_found`.

Задайте в `LINK_PUBLIC_BASE_URL` внешний адрес Redirect для поля `short_url`. Необязательный `password` задаётся при создании (одна строка, 1–256 символов). В базе хранится хеш Argon2id, в карточке есть только `has_password`.

PATCH меняет `title`, `max_uses` и срок действия. Передайте либо положительное число секунд `ttl_seconds`, либо `expires_at` в ISO 8601 с часовым поясом. Ответы используют UTC. Пропущенные поля сохраняются. Значение null для `expires_at`, `max_uses` или `title` снимает настройку. Лимит ниже счётчика запрещён. Редактируется только `active`, остальные статусы дают `409 link_not_active`. Приоритет статусов — `revoked`, `expired`, `limit_reached`, `active`.

Пример ответа 422

```json
{"code":"validation_error","message":"Проверь поля формы.","fields":{"original_url":"Укажи абсолютный URL с http:// или https://."}}
```

### Статистика переходов

`GET /api/v1/links/{id}/analytics?period=7d` принимает UUID ссылки из карточки. Владелец видит статистику в том числе после отзыва, истечения срока или исчерпания лимита. Для чужой или удалённой ссылки ответ — `404 link_not_found`.

- `7d` (по умолчанию) и `30d` включают сегодня и предыдущие 6 или 29 календарных дней по UTC. График содержит ровно 7 или 30 точек даже для новой ссылки.
- `all` включает все даты от создания ссылки до сегодня по UTC.
- Другой период даёт `422 validation_error` с пояснением в `fields.period`.

Пример для `period=all`, если ссылка создана вчера и сегодня было два перехода

```json
{
  "period": "all",
  "total_visits": 2,
  "days": [
    {"date": "2026-12-12", "count": 0},
    {"date": "2026-12-13", "count": 2}
  ]
}
```

`days` идёт по возрастанию дат без пропусков. `total_visits` — сумма `count` за выбранный период. Link группирует визиты по времени перехода `visited_at`. События приходят через RabbitMQ асинхронно, поэтому статистика может отставать от счётчика `use_count` в карточке. Чтение статистики не расходует лимит.

## Разрешение перехода для Redirect

`POST /internal/links/{short_code}/authorize` вызывается только из внутренней сети. Не проксируйте `/internal/` на публичный домен. В общей Docker-сети, где Link доступен как `link`, задайте следующие параметры.

| Сервис | Переменная | Значение |
|---|---|---|
| Link | `REDIRECT_SERVICE_TOKEN` | Отдельный случайный секрет для пары Redirect и Link |
| Redirect | `INTERNAL_SERVICE_TOKEN` | То же значение, что у Link в `REDIRECT_SERVICE_TOKEN` |
| Redirect | `LINK_SERVICE_URL` | `http://link:8000` |

В самом Link переменная `INTERNAL_SERVICE_TOKEN` используется только для обращений к Auth. Для запроса к Link Redirect передаёт `Authorization: Bearer <INTERNAL_SERVICE_TOKEN>` и JSON `{}` при открытии или `{"password":"..."}` при отправке формы. Пользовательские JWT и API-ключи доступа к этому маршруту не дают.

| HTTP | Ответ |
|---|---|
| 200 | `link_id` и `original_url`, одно использование учтено |
| 401 | `unauthorized` для ошибки служебного токена, `password_required` для показа формы, `password_invalid` для неверного пароля |
| 404 | `link_not_found` |
| 410 | `link_revoked`, `link_expired` или `link_limit_reached` |
| 422 | `validation_error` для неверного тела |
| 503 | `authorize_unavailable` при перегрузке или истечении времени на разрешение перехода |

При тайм-ауте Redirect в 1 с Link отводит 850 мс от входа в обработчик на принятие решения. Остаток предусмотрен для фиксации транзакции и доставки ответа. В каждом процессе одновременно выполняются до двух запросов с паролем. Ожидание свободного места входит в эти 850 мс и не занимает соединение с БД. Запросы без пароля проходят отдельно.

Перед фиксацией счётчика Link проверяет время и разрыв соединения с Redirect. Если время вышло или разрыв уже обнаружен, Link откатывает транзакцию. Это ограничение на списание, а не жёсткий тайм-аут SQL или Argon2. Если ответ потерялся после последней проверки, списание возможно.

Отзыв, срок и лимит проверяются до пароля. После проверки пароля Link блокирует исходную запись по UUID и повторно проверяет ограничения в PostgreSQL. Только успешный условный UPDATE увеличивает счётчик. Не повторяйте запрос автоматически при тайм-ауте, так как переход может быть уже учтён. События аналитики публикует Redirect.

## Кэш коротких кодов в Redis

В общей сборке добавьте в `services.link.environment` настройки существующего Redis. Для стандартного порта хватает одной переменной.

```yaml
REDIS_HOST: redis
REDIS_PORT: "6379"
```

Если Redis требует пароль, передайте `REDIS_PASSWORD` из окружения стенда. Для `link-migrate` эти параметры не нужны. Без `REDIS_HOST` Link работает напрямую с PostgreSQL. При ошибке Redis запрос продолжается через БД. На каждую команду кэша отводится 50 мс, включая поиск адреса, без повторных попыток в клиенте.

Ключ `link:code:<short_code>` хранит только UUID на 5 минут. Срок кэша не определяет срок действия ссылки. Ключи ограничения попыток ввода пароля у Redirect имеют другой префикс.

После создания ссылки Link сохраняет UUID. При попадании в кэш для ссылки без пароля можно сразу заблокировать строку по UUID и коду, пропустив предварительный запрос. При промахе или несовпадении Link ищет запись по коду и заполняет кэш после успешного перехода. После PATCH, отзыва или удаления Link удаляет ключ после фиксации транзакции.

PostgreSQL остаётся источником адреса, правил доступа и счётчика. Даже если при сбое в кэше остался старый UUID, Link проверит код, пароль, отзыв, срок и лимит в БД. Только успешный переход увеличивает `use_count`.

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

Для интеграционного теста задайте `LINK_MIGRATION_TEST_DATABASE_URL` с адресом отдельной чистой тестовой базы PostgreSQL и запустите `uv run --locked pytest tests/test_migrations.py`. Тест применяет миграцию к этой базе. Для тестов API задайте `LINK_API_TEST_DATABASE_URL` с адресом другой выделенной тестовой базы и выполните `uv run --locked pytest tests/test_links_postgres.py`. Тесты применяют миграции и оставляют тестовые записи. В CI обе базы поднимаются автоматически.

## Docker

```sh
docker build -t url-shortener-link .
docker run --rm -p 127.0.0.1:8000:8000 url-shortener-link
```

Запуск миграции из образа: `docker run --rm --network <сеть-приложения> --env-file .env url-shortener-link alembic upgrade head`. В `LINK_DATABASE_URL` укажите адрес PostgreSQL, доступный из контейнера.


## События переходов из RabbitMQ

Link подписывается на события [Redirect v1](https://github.com/url-shortener-team/url-shortener-redirect/blob/1a6fb57/docs/contracts/visit-event.md) при старте FastAPI. Используйте один брокер и один vhost с Redirect. В окружении Link задайте `LINK_DATABASE_URL`, `RABBITMQ_HOST`, `RABBITMQ_USER`, `RABBITMQ_PASSWORD`. Значения по умолчанию для `RABBITMQ_PORT` и `RABBITMQ_VHOST` — `5672` и `/`. Без хоста RabbitMQ приложение запускается в режиме HTTP без сбора статистики. При заданном хосте нужны непустые учётные данные и адрес БД.

1. Примените миграции и запустите Link. Обоим сервисам нужен доступ к durable topic exchange `link.events`. Link объявляет durable очередь `link-service.visits` и привязывает её по ключу `link.visited`.
2. Перед первым переходом проверьте наличие очереди и подписчика в RabbitMQ. Без привязки ранние сообщения могут потеряться. Старт HTTP ждёт подписку до пяти секунд. Если брокер недоступен, Link продолжает подключаться в фоне с паузой в три секунды. Ответ `/health` проверяет только HTTP.
3. Redirect отправляет JSON после разрешённого перехода. Link записывает `visited_at` из сообщения в UTC в `links.link_visits`. Поле `use_count` изменяет только `authorize`.

Пример сообщения

```json
{"schema_version":1,"event_id":"01939f2c-7b1e-7cc4-9a51-3b2f4c8d9e10","link_id":"2f6b7c1e-3d4a-4f5b-8c9d-0e1f2a3b4c5d","visited_at":"2026-12-09T12:34:56.789Z"}
```

Link подтверждает доставку после завершения транзакции. Повторный `event_id` не создаёт вторую запись. Событие для отсутствующего UUID подтверждается без записи, чтобы не восстанавливать удалённую историю. Ограничения ссылки на момент обработки повторно не проверяются.

При ошибке формата или БД Link делает до трёх попыток за одну доставку с паузами 0,25 и 1 с. Затем RabbitMQ направляет сообщение через `link-service.visits.dlx` в очередь `link-service.visits.dlq` для разбора. При обрыве связи до ACK возможна повторная доставка. Не подключайте к рабочей очереди тестовый экземпляр с другой БД.

### Проверка очереди и кэша в Docker Compose

Отдельный локальный стенд запускает PostgreSQL, Redis и RabbitMQ на случайных портах loopback. Нужны Docker Compose и uv. Запускайте из корня репозитория в PowerShell.

```powershell
docker compose -p link-visits-test -f compose.visits-test.yaml up -d --wait
$pgPort = (docker compose -p link-visits-test -f compose.visits-test.yaml port postgres 5432).Split(':')[-1]
$env:LINK_API_TEST_DATABASE_URL = "postgresql+psycopg://link_test:link_test@127.0.0.1:$pgPort/postgres"
$env:LINK_TEST_RABBITMQ_PORT = (docker compose -p link-visits-test -f compose.visits-test.yaml port rabbitmq 5672).Split(':')[-1]
$env:LINK_TEST_REDIS_PORT = (docker compose -p link-visits-test -f compose.visits-test.yaml port redis 6379).Split(':')[-1]
uv run --locked pytest tests/test_links_postgres.py tests/test_visit_consumer.py tests/test_visits_rabbitmq.py
docker compose -p link-visits-test -f compose.visits-test.yaml down -v
```

Тесты применяют миграции и проверяют запись визитов, повтор события, удалённую ссылку, DLQ, инвалидацию кэша, устаревшие ключи, отказ Redis и конкурентные переходы. Используйте только выделенный тестовый стенд.

## Релизы и готовый Docker-образ

GitHub Actions в `.github/workflows/ci.yml` проверяет заголовок PR. После слияния в `main` и успешных проверок скрипт `.github/scripts/versioning.py` определяет версию по заголовку и описанию PR, как в Auth Service.

| Заголовок PR | Результат для 0.1.0 |
|---|---|
| `feat: ...`, `feat(links): ...` | 0.2.0 |
| `fix: ...`, `perf: ...`, `refactor: ...`, `chore: ...` | 0.1.1 |
| `feat!: ...` или строка `BREAKING CHANGE: ...` в описании | 1.0.0 |
| `docs: ...`, `test: ...`, `ci: ...`, `build: ...`, `style: ...` без несовместимых изменений | Без релиза |

Открытие PR и прямой push без связанного слияния не публикуют образ. Для релиза GitHub Actions обновляет версии в `pyproject.toml` и `uv.lock`, отправляет коммит и тег `vX.Y.Z` одной операцией и собирает из этого коммита образ для `linux/amd64`. В GHCR появляются теги `X.Y.Z` и `sha-<полный SHA коммита версии>`. Ссылки и digest доступны в итогах задания **Publish Docker image**. Перед созданием следующей ветки обновите локальный main после завершения релиза.

Пример скачивания версии 0.1.1 при наличии доступа к пакету в GHCR

```sh
docker pull ghcr.io/url-shortener-team/url-shortener-link:0.1.1
```

Используйте этот адрес образа вместо локального имени в командах Docker выше. Для запуска по-прежнему нужны настройки окружения и миграции. Секреты приложения в образ не входят.

Для выпуска используется встроенный `GITHUB_TOKEN`. Заданию версии нужны запись в main и создание тега, заданию публикации — запись пакетов. Если тег создан, но сборка образа не прошла, повторите упавшее задание в Actions. Тег вручную перемещать не нужно.
