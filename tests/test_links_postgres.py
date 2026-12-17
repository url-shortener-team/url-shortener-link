import asyncio
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx2
import jwt
import pytest
from alembic import command
from alembic.config import Config
from argon2 import PasswordHasher
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import Header
from fastapi.testclient import TestClient
from redis import Redis
from redis.exceptions import TimeoutError as RedisTimeout
from sqlalchemy import select

from app import routes
from app.auth import current_user_id
from app.main import app
from app.storage import engine, links, record_visit, reservations

URL = "/api/v1/links"
TARGET = "https://example.org/a?b=1#c"


@pytest.fixture(scope="module", autouse=True)
def database():
    dsn = os.getenv("LINK_API_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set LINK_API_TEST_DATABASE_URL to use a dedicated test database.")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("LINK_DATABASE_URL", dsn)
        patch.setenv("LINK_PUBLIC_BASE_URL", "https://short.example/")
        patch.delenv("REDIS_HOST", raising=False)
        if port := os.getenv("LINK_TEST_REDIS_PORT"):
            patch.setenv("REDIS_HOST", "127.0.0.1")
            patch.setenv("REDIS_PORT", port)
            patch.delenv("REDIS_PASSWORD", raising=False)
        command.upgrade(Config("alembic.ini"), "head")
        engine.cache_clear()
        try:
            yield
        finally:
            engine().dispose()
            engine.cache_clear()


@pytest.fixture
def client(monkeypatch):
    def owner(test_owner: UUID = Header()) -> UUID:
        return test_owner

    monkeypatch.setitem(app.dependency_overrides, current_user_id, owner)
    with TestClient(app, headers={"test-owner": str(uuid4())}) as client:
        yield client


def create(client, **kwargs):
    response = client.post(URL, json={"original_url": TARGET, **kwargs})
    assert response.status_code == 201, response.text
    return response.json()


def test_create_edit_revoke_delete(client):
    assert client.get(URL).json() == []
    first = create(client)
    assert first["has_password"] is False
    code = uuid4().hex
    item = create(
        client,
        short_code=code,
        title="Docs",
        password="test-secret",
        ttl_seconds=600,
        max_uses=10,
    )
    path = URL + "/" + item["id"]
    assert item["original_url"] == TARGET
    assert item["short_url"] == "https://short.example/" + code
    assert (
        item["has_password"] and "password" not in item and "password_hash" not in item
    )
    assert item["status"] == "active" and item["use_count"] == 0
    assert datetime.fromisoformat(item["expires_at"]) - datetime.fromisoformat(
        item["created_at"]
    ) == timedelta(seconds=600)
    with engine().connect() as conn:
        hashed = conn.scalar(
            select(links.c.password_hash).where(links.c.short_code == code)
        )
        assert hashed.startswith("$argon2id$") and PasswordHasher().verify(
            hashed, "test-secret"
        )
    assert client.get(path).json() == item
    assert client.get(URL).json() == [item, first]
    for field in ("short_code", "password", "original_url", "user_id"):
        assert client.patch(path, json={field: "invalid"}).status_code == 422
    updated = client.patch(path, json={"title": "New"}).json()
    assert updated == {**item, "title": "New"}
    cleared = client.patch(
        path, json={"title": None, "expires_at": None, "max_uses": None}
    ).json()
    assert cleared == {**item, "title": None, "expires_at": None, "max_uses": None}
    revoked = client.post(path + "/revoke").json()
    assert revoked["status"] == "revoked" and revoked["revoked_at"]
    assert client.post(path + "/revoke").json() == revoked
    assert client.patch(path, json={"title": "new"}).status_code == 409
    deleted = client.delete(path)
    assert deleted.status_code == 204 and not deleted.content
    assert client.get(path).status_code == 404


def test_ownership_and_reservation(client):
    other = {"test-owner": str(uuid4())}
    code = "Ab" + uuid4().hex[:12]
    item = create(client, short_code=code)
    path = URL + "/" + item["id"]
    assert client.get(URL, headers=other).json() == []
    for response in [
        client.get(path, headers=other),
        client.get(path + "/analytics", headers=other),
        client.patch(path, headers=other, json={"title": "no"}),
        client.post(path + "/revoke", headers=other),
        client.delete(path, headers=other),
    ]:
        assert response.status_code == 404
        assert response.json()["code"] == "link_not_found"
    assert client.get(path).json() == item
    create(client, short_code=code.lower())
    payload = {"original_url": TARGET, "short_code": code}
    assert client.post(URL, json=payload).status_code == 409
    client.post(path + "/revoke")
    assert client.post(URL, json=payload, headers=other).status_code == 409
    assert client.delete(path).status_code == 204
    conflict = client.post(URL, json=payload, headers=other)
    assert (
        conflict.status_code == 409 and conflict.json()["code"] == "short_code_conflict"
    )
    assert create(client, short_code=code)["id"] != item["id"]


def test_expiration_and_limit(client):
    expired = create(client, expires_at="2020-03-01T03:00:00+03:00")
    assert (
        expired["status"] == "expired"
        and expired["expires_at"] == "2020-03-01T00:00:00Z"
    )
    assert (
        client.patch(URL + "/" + expired["id"], json={"ttl_seconds": 3600}).status_code
        == 409
    )
    item = create(client)
    path = URL + "/" + item["id"]
    with engine().begin() as conn:
        conn.execute(
            links.update().where(links.c.id == UUID(item["id"])).values(use_count=2)
        )
    assert client.patch(path, json={"max_uses": 1}).status_code == 422
    assert client.patch(path, json={"max_uses": 2}).json()["status"] == "limit_reached"
    assert client.patch(path, json={"max_uses": None}).status_code == 409
    for card in (expired, item):
        assert client.get(f"{URL}/{card['id']}/analytics").status_code == 200
        response = client.post(
            URL,
            json={"original_url": TARGET, "short_code": card["short_code"]},
            headers={"test-owner": str(uuid4())},
        )
        assert response.status_code == 409


def test_analytics_periods_and_utc_boundaries(client, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return datetime(2026, 1, 3, 12, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(routes, "datetime", Clock)
    link_id = UUID(create(client)["id"])
    path = f"{URL}/{link_id}/analytics"
    with engine().begin() as conn:
        conn.execute(
            links.update()
            .where(links.c.id == link_id)
            .values(created_at=datetime(2025, 12, 4, 15, tzinfo=UTC), use_count=99)
        )
    for when in (
        "2025-12-04T23:59:59.999Z",  # all only
        "2025-12-05T00:00:00Z",  # first day of 30d
        "2025-12-28T02:59:59.999+03:00",  # still December 27 UTC
        "2025-12-28T03:00:00+03:00",  # first day of 7d
        "2026-01-03T00:00:00Z",
        "2026-01-03T10:00:00Z",
        "2026-01-04T00:00:00Z",  # next day excluded
    ):
        record_visit(uuid4(), link_id, datetime.fromisoformat(when))
    record_visit(
        uuid4(), UUID(create(client)["id"]), datetime(2026, 1, 3, 12, tzinfo=UTC)
    )

    week = client.get(path).json()
    assert week == client.get(path + "?period=7d").json()
    assert week == {
        "period": "7d",
        "total_visits": 3,
        "days": [
            {"date": "2025-12-28", "count": 1},
            {"date": "2025-12-29", "count": 0},
            {"date": "2025-12-30", "count": 0},
            {"date": "2025-12-31", "count": 0},
            {"date": "2026-01-01", "count": 0},
            {"date": "2026-01-02", "count": 0},
            {"date": "2026-01-03", "count": 2},
        ],
    }
    month = client.get(path + "?period=30d").json()
    assert month["period"] == "30d" and month["total_visits"] == 5
    assert len(month["days"]) == 30
    assert month["days"][0] == {"date": "2025-12-05", "count": 1}
    assert month["days"][-7:] == week["days"]
    history = client.get(path + "?period=all").json()
    assert history["period"] == "all" and history["total_visits"] == 6
    assert history["days"] == [{"date": "2025-12-04", "count": 1}, *month["days"]]
    assert client.get(f"{URL}/{link_id}").json()["use_count"] == 99


def test_analytics_survives_revoke_but_not_code_reuse(client):
    item = create(client)
    path = f"{URL}/{item['id']}"
    empty = client.get(path + "/analytics").json()
    assert empty["total_visits"] == 0 and len(empty["days"]) == 7
    assert all(day["count"] == 0 for day in empty["days"])
    record_visit(uuid4(), UUID(item["id"]), datetime.now(UTC))
    assert client.post(path + "/revoke").status_code == 200
    assert client.get(path + "/analytics?period=all").json()["total_visits"] == 1
    assert client.delete(path).status_code == 204
    missing = client.get(path + "/analytics")
    assert missing.status_code == 404 and missing.json()["code"] == "link_not_found"
    new = create(client, short_code=item["short_code"])
    result = client.get(f"{URL}/{new['id']}/analytics?period=all").json()
    assert result["total_visits"] == 0


def test_retry_generated_code(client, monkeypatch):
    old = create(client)
    new = uuid4().hex
    codes = iter([old["short_code"], new])
    monkeypatch.setattr(routes, "generate_code", lambda: next(codes))
    assert create(client)["short_code"] == new


def test_concurrent_reservations(client):
    code = uuid4().hex
    start = Barrier(8, timeout=10)

    def attempt(owner):
        start.wait()
        return client.post(
            URL,
            json={"original_url": TARGET, "short_code": code},
            headers={"test-owner": str(owner)},
        ).status_code

    owners = [uuid4() for _ in range(8)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(attempt, owners))
    assert sorted(results) == [201] + [409] * 7
    winner = owners[results.index(201)]
    with engine().connect() as conn:
        for table in (links, reservations):
            assert (
                conn.execute(
                    select(table.c.user_id).where(table.c.short_code == code)
                ).scalar_one()
                == winner
            )


def test_failed_insert_rolls_back_reservation(client, monkeypatch):
    from sqlalchemy.exc import IntegrityError

    from app import storage

    first = create(client)
    code = uuid4().hex
    with monkeypatch.context() as patch:
        patch.setattr(storage, "uuid4", lambda: UUID(first["id"]))
        with pytest.raises(IntegrityError, match="pk_links"):
            create(client, short_code=code)
    with engine().connect() as conn:
        assert (
            conn.scalar(
                select(reservations.c.user_id).where(reservations.c.short_code == code)
            )
            is None
        )
    response = client.post(
        URL,
        json={"original_url": TARGET, "short_code": code},
        headers={"test-owner": str(uuid4())},
    )
    assert response.status_code == 201


def test_jwt_and_api_key_share_ownership(monkeypatch):
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    monkeypatch.setenv("JWT_PUBLIC_KEY", pem.decode())
    monkeypatch.setenv("JWT_ISSUER", "test-auth")
    monkeypatch.setenv("JWT_AUDIENCE", "test-api")
    monkeypatch.setenv("AUTH_SERVICE_URL", "http://auth-service:8000")
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "test-service-secret")
    now = int(time.time())
    user_id = str(uuid4())
    claims = {
        "sub": user_id,
        "iss": "test-auth",
        "aud": "test-api",
        "iat": now,
        "exp": now + 900,
    }
    token = jwt.encode(claims, private, algorithm="RS256")
    owner = {"Authorization": "Bearer " + token}
    api = {"X-API-Key": "usk_example"}
    responses = iter(
        [
            httpx2.Response(200, json={"user_id": user_id}),
            httpx2.Response(200, json={"user_id": user_id}),
            httpx2.Response(200, json={"user_id": str(uuid4())}),
            httpx2.Response(401),
        ]
    )
    with (
        TestClient(app) as client,
        httpx2.Client(
            transport=httpx2.MockTransport(lambda request: next(responses))
        ) as mock,
    ):
        monkeypatch.setattr(app.state, "auth_client", mock)
        created = client.post(URL, headers=owner, json={"original_url": TARGET})
        assert created.status_code == 201
        path = URL + "/" + created.json()["id"]
        assert (
            client.patch(path, headers=api, json={"title": "Updated"}).status_code
            == 200
        )
        assert client.get(path, headers=owner).json()["title"] == "Updated"
        stats = client.get(path + "/analytics", headers=owner)
        assert stats.status_code == 200
        assert client.get(path + "/analytics", headers=api).json() == stats.json()
        assert client.get(path, headers={"X-API-Key": "usk_other"}).status_code == 404
        assert client.get(path, headers=api).status_code == 401
        assert client.delete(path, headers=owner).status_code == 204


@pytest.fixture
def redirect(monkeypatch, client):
    monkeypatch.setenv("REDIRECT_SERVICE_TOKEN", "redirect-test")

    def send(code, body=None):
        return client.post(
            f"/internal/links/{code}/authorize",
            json={} if body is None else body,
            headers={"Authorization": "Bearer redirect-test"},
        )

    return send


@pytest.fixture
def redis_server():
    port = os.getenv("LINK_TEST_REDIS_PORT")
    if not port:
        pytest.skip("Set LINK_TEST_REDIS_PORT for the isolated Redis instance.")
    with Redis(host="127.0.0.1", port=int(port), decode_responses=True) as server:
        yield server


def test_cache_lifecycle(client, redirect, redis_server):
    item = create(client, short_code="Ab" + uuid4().hex[:12])
    code = item["short_code"]
    path = URL + "/" + item["id"]
    key = "link:code:" + code
    assert redis_server.get(key) == item["id"]
    assert 0 < redis_server.ttl(key) <= 300
    assert client.patch(path, json={"max_uses": 2}).status_code == 200
    assert not redis_server.exists(key)
    assert redirect(code).status_code == 200
    assert redis_server.get(key) == item["id"]
    assert redirect(code).status_code == 200
    assert redirect(code).json()["code"] == "link_limit_reached"
    assert client.delete(path).status_code == 204
    assert not redis_server.exists(key)


@pytest.mark.parametrize("reason", ["revoked", "expired"])
def test_stale_cache_cannot_allow_visit(client, redirect, redis_server, reason):
    item = create(client)
    code = item["short_code"]
    path = URL + "/" + item["id"]
    key = "link:code:" + code
    old = redis_server.get(key)
    assert old == item["id"]
    if reason == "revoked":
        assert client.post(path + "/revoke").status_code == 200
    else:
        assert (
            client.patch(path, json={"expires_at": "2020-01-01T00:00:00Z"}).status_code
            == 200
        )
    assert not redis_server.exists(key)
    # Simulate a delayed cache write arriving after invalidation.
    redis_server.set(key, old, ex=60)
    response = redirect(code)
    assert response.status_code == 410 and response.json()["code"] == "link_" + reason
    assert client.get(path).json()["use_count"] == 0


def test_stale_id_after_reuse_and_wrong_code(client, redirect, redis_server):
    old = create(client)
    code = old["short_code"]
    key = "link:code:" + code
    assert client.delete(URL + "/" + old["id"]).status_code == 204
    redis_server.set(key, old["id"], ex=60)
    assert redirect(code).status_code == 404
    new = create(client, short_code=code, password="locked")
    other = create(client)
    for wrong_id in (old["id"], other["id"], "broken"):
        redis_server.set(key, wrong_id, ex=60)
        assert redirect(code).json()["code"] == "password_required"
    assert client.get(URL + "/" + other["id"]).json()["use_count"] == 0
    assert client.get(URL + "/" + new["id"]).json()["use_count"] == 0
    assert redirect(code, {"password": "locked"}).json()["link_id"] == new["id"]
    assert redis_server.get(key) == new["id"]


@pytest.mark.parametrize("slow", [False, True])
def test_redis_timeout_falls_back_to_database(
    monkeypatch, client, redirect, caplog, slow
):
    async def timeout(*args, **kwargs):
        if slow:
            await asyncio.sleep(2)
            pytest.fail("The Redis deadline was not enforced")
        raise RedisTimeout("sensitive-data")

    with monkeypatch.context() as patch:
        patch.setattr(
            app.state.link_cache, "client", SimpleNamespace(execute_command=timeout)
        )
        item = create(client, max_uses=1)
        code = item["short_code"]
        path = URL + "/" + item["id"]
        assert redirect(code).status_code == 200
        assert redirect(code).json()["code"] == "link_limit_reached"
        assert client.post(path + "/revoke").status_code == 200
        assert redirect(code).json()["code"] == "link_revoked"
        assert client.delete(path).status_code == 204
        assert redirect(code).status_code == 404
    assert "cache GET failed" in caplog.text
    assert "sensitive-data" not in caplog.text


def test_authorize_password_and_priority(client, redirect):
    item = create(client, password="test-secret", max_uses=1)
    code = item["short_code"]
    path = URL + "/" + item["id"]
    missing = redirect(uuid4().hex)
    assert missing.status_code == 404 and missing.json()["code"] == "link_not_found"
    required = redirect(code)
    assert (
        required.status_code == 401 and required.json()["code"] == "password_required"
    )
    invalid = redirect(code, {"password": "wrong-input"})
    assert invalid.status_code == 401 and invalid.json()["code"] == "password_invalid"
    assert "wrong-input" not in invalid.text
    assert client.get(path).json()["use_count"] == 0
    success = redirect(code, {"password": "test-secret"})
    assert success.status_code == 200
    assert success.json() == {"link_id": item["id"], "original_url": TARGET}
    gone = redirect(code)
    assert gone.status_code == 410 and gone.json()["code"] == "link_limit_reached"
    assert client.get(path).json()["use_count"] == 1
    client.post(path + "/revoke")
    assert redirect(code).json()["code"] == "link_revoked"
    expired = create(client, password="secret", expires_at="2020-01-01T00:00:00Z")
    assert redirect(expired["short_code"]).json()["code"] == "link_expired"
    assert client.get(URL + "/" + expired["id"]).json()["use_count"] == 0


def test_authorize_unlimited(client, redirect):
    item = create(client, short_code="Ab" + uuid4().hex[:12])
    assert redirect(item["short_code"].lower()).status_code == 404
    for _ in range(3):
        assert redirect(item["short_code"]).status_code == 200
    assert client.get(URL + "/" + item["id"]).json()["use_count"] == 3


@pytest.mark.parametrize("reason", ["disconnect", "deadline"])
def test_rollback_before_commit(client, redirect, monkeypatch, reason):
    from app import authorize

    item = create(client, max_uses=1)
    now = 0.0

    async def check_connection(self):
        nonlocal now
        # A plain visit checks the connection after UPDATE, before COMMIT.
        now = authorize.AUTHORIZE_SECONDS
        return reason == "disconnect"

    with monkeypatch.context() as patch:
        if reason == "deadline":
            patch.setattr(authorize, "monotonic", lambda: now)
        patch.setattr(authorize.Request, "is_disconnected", check_connection)
        response = redirect(item["short_code"])
    assert response.status_code == 503
    assert response.json()["code"] == "authorize_unavailable"
    assert client.get(URL + "/" + item["id"]).json()["use_count"] == 0
    assert redirect(item["short_code"]).status_code == 200


def test_expired_password_check(client, redirect, monkeypatch):
    from app import authorize

    item = create(client, password="correct", max_uses=1)
    now = 0.0
    original = authorize.check_password

    def slow_check(*args):
        nonlocal now
        original(*args)
        now = authorize.AUTHORIZE_SECONDS + 1

    monkeypatch.setattr(authorize, "monotonic", lambda: now)
    monkeypatch.setattr(authorize, "check_password", slow_check)
    assert redirect(item["short_code"], {"password": "correct"}).status_code == 503
    assert client.get(URL + "/" + item["id"]).json()["use_count"] == 0


def test_busy_unlock_slots_do_not_block_plain_visits(client, redirect, monkeypatch):
    import anyio

    from app import authorize

    locked = create(client, password="correct")
    plain = create(client)
    with monkeypatch.context() as patch:
        patch.setattr(app.state, "unlock_slots", anyio.Semaphore(0))
        patch.setattr(authorize, "AUTHORIZE_SECONDS", 0.1)
        assert (
            redirect(locked["short_code"], {"password": "correct"}).status_code == 503
        )
        assert redirect(plain["short_code"]).status_code == 200
    assert client.get(URL + "/" + locked["id"]).json()["use_count"] == 0


def test_last_use_once(client, redirect):
    item = create(client, max_uses=2)
    code = item["short_code"]
    assert redirect(code).status_code == 200
    start = Barrier(10, timeout=10)

    def attempt(_):
        start.wait()
        return redirect(code)

    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(attempt, range(10)))
    assert sorted(r.status_code for r in results) == [200] + [410] * 9
    assert all(
        r.json()["code"] == "link_limit_reached"
        for r in results
        if r.status_code == 410
    )
    assert client.get(URL + "/" + item["id"]).json()["use_count"] == 2


@pytest.mark.parametrize("change", ["revoke", "expire", "replace"])
def test_policy_changed_during_password_check(monkeypatch, client, redirect, change):
    from threading import Event

    from app import authorize

    item = create(client, password="correct")
    path = URL + "/" + item["id"]
    code = item["short_code"]
    verified = Event()
    resume = Event()
    original = authorize.check_password

    def pause_after_password(*args):
        original(*args)
        verified.set()
        assert resume.wait(timeout=10)

    monkeypatch.setattr(authorize, "check_password", pause_after_password)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(redirect, code, {"password": "correct"})
        try:
            assert verified.wait(timeout=10)
            if change == "revoke":
                assert client.post(path + "/revoke").status_code == 200
                expected = (410, "link_revoked")
            elif change == "expire":
                assert (
                    client.patch(
                        path, json={"expires_at": "2020-01-01T00:00:00Z"}
                    ).status_code
                    == 200
                )
                expected = (410, "link_expired")
            else:
                assert client.delete(path).status_code == 204
                path = URL + "/" + create(client, short_code=code)["id"]
                expected = (404, "link_not_found")
        finally:
            resume.set()
        result = pending.result()
    assert (result.status_code, result.json()["code"]) == expected
    assert client.get(path).json()["use_count"] == 0
