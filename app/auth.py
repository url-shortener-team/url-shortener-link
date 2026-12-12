import os
from functools import lru_cache
from typing import Annotated
from uuid import UUID

import httpx2
import jwt
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
from cryptography.hazmat.primitives.serialization import load_pem_public_key
from fastapi import Request, Security
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer

from app.errors import ApiError
from app.schemas import Error

bearer = HTTPBearer(auto_error=False, bearerFormat="JWT", scheme_name="AccessToken")
api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False, scheme_name="ApiKey")


def unauthorized() -> ApiError:
    return ApiError(
        401, Error(code="unauthorized", message="Authentication is required.")
    )


def unavailable() -> ApiError:
    return ApiError(
        503,
        Error(code="auth_unavailable", message="Проверка доступа временно недоступна."),
    )


@lru_cache(maxsize=1)
def public_key(pem: str) -> RSAPublicKey:
    try:
        key = load_pem_public_key(pem.replace("\\n", "\n").encode())
    except ValueError, TypeError, UnsupportedAlgorithm:
        raise unavailable() from None
    if not isinstance(key, RSAPublicKey) or key.key_size < 2048:
        raise unavailable()
    return key


def jwt_owner(token: str) -> UUID:
    key = public_key(os.getenv("JWT_PUBLIC_KEY", ""))
    issuer = os.getenv("JWT_ISSUER", "url-shortener-auth")
    audience = os.getenv("JWT_AUDIENCE", "url-shortener-api")
    if not issuer or not audience:
        raise unavailable()
    try:
        claims = jwt.decode(
            token,
            key,
            algorithms=["RS256"],
            issuer=issuer,
            audience=audience,
            options={
                "require": ["sub", "iss", "aud", "iat", "exp"],
                "strict_aud": True,
            },
        )
        issued, expires = claims["iat"], claims["exp"]
        if (
            type(issued) is not int
            or type(expires) is not int
            or not 0 <= issued < expires
        ):
            raise unauthorized()
        return UUID(claims["sub"])
    except jwt.InvalidTokenError, ValueError, TypeError, OverflowError:
        raise unauthorized() from None


def api_key_owner(client: httpx2.Client, api_key: str) -> UUID:
    base = os.getenv("AUTH_SERVICE_URL", "").rstrip("/")
    secret = os.getenv("INTERNAL_SERVICE_TOKEN", "")
    if (
        not base.startswith(("http://", "https://"))
        or not secret
        or not secret.isascii()
        or not secret.isprintable()
        or " " in secret
    ):
        raise unavailable()
    try:
        response = client.post(
            f"{base}/internal/api-keys/verify",
            headers={"Authorization": f"Bearer {secret}"},
            json={"api_key": api_key},
        )
    except httpx2.HTTPError, httpx2.InvalidURL:
        raise unavailable() from None
    if response.status_code == 401:
        raise unauthorized()
    if response.status_code != 200:
        raise unavailable()
    try:
        user_id = response.json()["user_id"]
        if not isinstance(user_id, str):
            raise unavailable()
        return UUID(user_id)
    except KeyError, TypeError, ValueError:
        raise unavailable() from None


def current_user_id(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Security(bearer)],
    api_key: Annotated[str | None, Security(api_key_header)],
) -> UUID:
    # Count raw headers so an empty/invalid second credential cannot trigger fallback.
    headers = request.headers
    if len(headers.getlist("authorization")) + len(headers.getlist("x-api-key")) != 1:
        raise unauthorized()
    if credentials is not None:
        return jwt_owner(credentials.credentials)
    if api_key and api_key.strip():
        return api_key_owner(request.app.state.auth_client, api_key)
    raise unauthorized()
