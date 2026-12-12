import json
import time
from uuid import uuid4

import httpx2
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from app.main import app

URL = "/api/v1/links"


@pytest.fixture(scope="module")
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def claims():
    now = int(time.time())
    return {
        "sub": str(uuid4()),
        "iss": "url-shortener-auth",
        "aud": "url-shortener-api",
        "iat": now,
        "exp": now + 900,
    }


@pytest.fixture
def client(monkeypatch, signing_key):
    pem = signing_key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    monkeypatch.setenv("JWT_PUBLIC_KEY", pem.decode().replace("\n", "\\n"))
    monkeypatch.delenv("JWT_ISSUER", raising=False)
    monkeypatch.delenv("JWT_AUDIENCE", raising=False)
    monkeypatch.setenv("AUTH_SERVICE_URL", "http://auth-service:8000/")
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "test-service-secret")
    with TestClient(app) as client:

        def unexpected(*args, **kwargs):
            pytest.fail("Unexpected Auth request")

        monkeypatch.setattr(app.state.auth_client, "post", unexpected)
        yield client


def bearer(key, claims):
    return {"Authorization": "Bearer " + jwt.encode(claims, key, algorithm="RS256")}


def assert_unauthorized(response):
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"
    assert response.json() == {
        "code": "unauthorized",
        "message": "Authentication is required.",
    }


def test_security_schemes():
    spec = app.openapi()
    assert spec["components"]["securitySchemes"]["ApiKey"]["name"] == "X-API-Key"
    for path, operations in spec["paths"].items():
        if path.startswith(URL):
            for operation in operations.values():
                assert operation["security"] == [{"AccessToken": []}, {"ApiKey": []}]
                assert {"401", "503"} <= operation["responses"].keys()


@pytest.mark.parametrize("name", ["sub", "iat", "exp", "aud", "iss"])
def test_missing_claim(client, claims, signing_key, name):
    del claims[name]
    assert_unauthorized(client.get(URL, headers=bearer(signing_key, claims)))


@pytest.mark.parametrize(
    "changes",
    [
        {"sub": "bad-id"},
        {"iat": -1},
        {"exp": 1},
        {"iat": 4102444800, "exp": 4102444900},
        {"iss": "another"},
        {"aud": "another"},
        {"aud": ["url-shortener-api"]},
        {"exp": "4102444800"},
        {"iat": True},
        {"iat": []},
    ],
)
def test_bad_claims(client, claims, signing_key, changes):
    assert_unauthorized(client.get(URL, headers=bearer(signing_key, claims | changes)))


def test_wrong_key_and_algorithm(client, claims):
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    assert_unauthorized(client.get(URL, headers=bearer(other, claims)))
    token = jwt.encode(claims, "x" * 64, algorithm="HS256")
    assert_unauthorized(client.get(URL, headers={"Authorization": "Bearer " + token}))


def test_missing_or_ambiguous_credentials(client, claims, signing_key):
    valid = bearer(signing_key, claims)
    for headers in [
        {},
        {"X-API-Key": " "},
        {"Authorization": "Basic xxx"},
        {"Authorization": "Bearer broken"},
        valid | {"X-API-Key": "usk_example"},
        [("X-API-Key", "one"), ("X-API-Key", "two")],
        list(valid.items()) * 2,
    ]:
        assert_unauthorized(client.get(URL, headers=headers))
    assert client.get("/health").status_code == 200


def test_local_jwt(client, claims, signing_key, monkeypatch):
    # Invalid path parameter is checked after authentication, without accessing storage.
    headers = bearer(signing_key, claims)
    monkeypatch.delenv("AUTH_SERVICE_URL")
    assert client.get(URL + "/invalid", headers=headers).status_code == 422
    monkeypatch.setenv("JWT_ISSUER", "custom")
    monkeypatch.setenv("JWT_AUDIENCE", "private")
    assert_unauthorized(client.get(URL, headers=headers))
    headers = bearer(signing_key, claims | {"iss": "custom", "aud": "private"})
    assert client.get(URL + "/invalid", headers=headers).status_code == 422
    monkeypatch.setenv("JWT_PUBLIC_KEY", "invalid")
    assert client.get(URL, headers=headers).status_code == 503


@pytest.mark.parametrize(
    "status,payload",
    [
        (401, {}),
        (422, {}),
        (500, {}),
        (302, {}),
        (200, {}),
        (200, {"user_id": 42}),
        (200, {"user_id": "broken"}),
        (200, None),
        (None, None),
    ],
)
def test_verify_failures(client, monkeypatch, status, payload):
    def verify(request):
        assert request.method == "POST"
        assert str(request.url) == "http://auth-service:8000/internal/api-keys/verify"
        assert request.headers["authorization"] == "Bearer test-service-secret"
        assert "x-api-key" not in request.headers
        assert json.loads(request.content) == {"api_key": "usk_example"}
        if status is None:
            raise httpx2.ReadTimeout("Auth offline")
        if payload is None:
            return httpx2.Response(status, text="unexpected response")
        return httpx2.Response(status, json=payload)

    with httpx2.Client(transport=httpx2.MockTransport(verify)) as mock:
        monkeypatch.setattr(app.state, "auth_client", mock)
        response = client.get(URL, headers={"X-API-Key": "usk_example"})
    if status == 401:
        assert_unauthorized(response)
    else:
        assert response.status_code == 503
        assert response.json()["code"] == "auth_unavailable"
    assert (
        "usk_example" not in response.text
        and "test-service-secret" not in response.text
    )


def test_api_key_requires_service_config(client, monkeypatch):
    monkeypatch.delenv("INTERNAL_SERVICE_TOKEN")
    assert client.get(URL, headers={"X-API-Key": "usk_example"}).status_code == 503
