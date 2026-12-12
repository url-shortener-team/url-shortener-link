import pytest
from fastapi.testclient import TestClient

from app.main import app

URL = "/internal/links/abc123/authorize"


def test_internal_security(monkeypatch):
    monkeypatch.setenv("REDIRECT_SERVICE_TOKEN", "redirect-secret")
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "auth-secret")
    header = ("Authorization", "Bearer redirect-secret")
    with TestClient(app) as client:
        for headers in [
            {},
            {"Authorization": "Bearer auth-secret"},
            {"X-API-Key": "usk_example"},
            {"Authorization": "Basic redirect-secret"},
            [header, header],
        ]:
            response = client.post(URL, json={}, headers=headers)
            assert response.status_code == 401
            assert response.json()["code"] == "unauthorized"
        monkeypatch.delenv("REDIRECT_SERVICE_TOKEN")
        assert client.post(URL, json={}, headers=[header]).status_code == 401


@pytest.mark.parametrize(
    "body",
    [
        {"password": None},
        {"password": 123},
        {"password": "secret", "user_id": "id"},
        [],
    ],
)
def test_bad_request(monkeypatch, body):
    monkeypatch.setenv("REDIRECT_SERVICE_TOKEN", "redirect-token")
    with TestClient(app) as client:
        response = client.post(
            URL, json=body, headers={"Authorization": "Bearer redirect-token"}
        )
        assert response.status_code == 422
        assert response.json()["code"] == "validation_error"
        assert "secret" not in response.text


def test_internal_openapi():
    op = app.openapi()["paths"]["/internal/links/{short_code}/authorize"]["post"]
    assert op["security"] == [{"RedirectService": []}]
    assert {"200", "401", "404", "410", "422"} <= op["responses"].keys()
