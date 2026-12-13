from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.auth import current_user_id
from app.main import app

URL = "/api/v1/links"


def test_requires_authenticated_owner():
    with TestClient(app) as client:
        response = client.get(URL, headers={"X-User-Id": str(uuid4())})
        assert response.status_code == 401
        assert response.json()["code"] == "unauthorized"
        assert response.headers["WWW-Authenticate"] == "Bearer"


def test_openapi():
    spec = app.openapi()
    for path in (URL, URL + "/{id}", URL + "/{id}/revoke", URL + "/{id}/analytics"):
        for operation in spec["paths"][path].values():
            schema = operation["responses"]["422"]["content"]["application/json"][
                "schema"
            ]
            assert schema["$ref"].endswith("/ValidationErrorResponse")
    analytics = spec["paths"][URL + "/{id}/analytics"]["get"]
    period = next(p for p in analytics["parameters"] if p["name"] == "period")
    assert period["in"] == "query" and period["schema"]["default"] == "7d"
    assert period["schema"]["enum"] == ["7d", "30d", "all"]
    definitions = spec["components"]["schemas"]
    assert "fields" in definitions["ValidationErrorResponse"]["required"]
    assert "password_hash" not in definitions["LinkCard"]["properties"]


def test_analytics_auth_and_period(monkeypatch):
    path = f"{URL}/{uuid4()}/analytics"
    with TestClient(app) as client:
        assert client.get(path).status_code == 401
        monkeypatch.setitem(app.dependency_overrides, current_user_id, lambda: uuid4())
        for value in ("", "14d", "ALL"):
            response = client.get(path, params={"period": value})
            assert response.status_code == 422
            assert response.json()["code"] == "validation_error"
            assert set(response.json()["fields"]) == {"period"}


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("original_url", "ftp://example.com"),
        ("original_url", "https:example.com"),
        ("original_url", "https://example.com\r\nsecret"),
        ("original_url", "/relative"),
        ("short_code", "xx"),
        ("short_code", "Язык"),
        ("short_code", "a" * 33),
        ("short_code", "bad-code"),
        ("max_uses", 0),
        ("max_uses", True),
        ("max_uses", 2**63),
        ("ttl_seconds", 0),
        ("ttl_seconds", None),
        ("ttl_seconds", 2**63 - 1),
        ("expires_at", "2030-01-01T10:00:00"),
        ("password", ""),
        ("password", "a" * 257),
        ("user_id", str(uuid4())),
    ],
)
def test_bad_input(monkeypatch, field, value):
    monkeypatch.setitem(app.dependency_overrides, current_user_id, lambda: uuid4())
    with TestClient(app) as client:
        body = {"original_url": "https://example.com", field: value}
        response = client.post(URL, json=body)
        assert response.status_code == 422
        assert response.json()["code"] == "validation_error"
        assert field in response.json()["fields"]


def test_multiple_errors_and_no_secret_echo(monkeypatch):
    monkeypatch.setitem(app.dependency_overrides, current_user_id, lambda: uuid4())
    with TestClient(app) as client:
        response = client.post(URL, json={"short_code": "!", "password": "very-secret"})
        assert set(response.json()["fields"]) == {"short_code", "original_url"}
        assert "very-secret" not in response.text
        response = client.post(
            URL,
            json={
                "original_url": "https://example.org",
                "expires_at": None,
                "ttl_seconds": 1,
            },
        )
        assert response.status_code == 422
        assert "ttl_seconds" in response.json()["fields"]
