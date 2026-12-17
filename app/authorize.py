import os
import re
import secrets
from dataclasses import dataclass
from time import monotonic
from typing import Annotated
from uuid import UUID

import anyio
import sqlalchemy as sa
from argon2.exceptions import VerifyMismatchError
from fastapi import APIRouter, BackgroundTasks, Depends, Request, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, SecretStr, field_validator
from pydantic.json_schema import SkipJsonSchema

from app.auth import unauthorized
from app.cache import Cache
from app.errors import ApiError
from app.policy import hasher, status
from app.schemas import Error, ValidationErrorResponse
from app.storage import engine, links

service_bearer = HTTPBearer(auto_error=False, scheme_name="RedirectService")
AUTHORIZE_SECONDS = 0.85  # Leave room for commit and delivery within Redirect's 1 s.


async def require_redirect(
    request: Request,
    credentials: Annotated[
        HTTPAuthorizationCredentials | None, Security(service_bearer)
    ],
) -> None:
    expected = os.getenv("REDIRECT_SERVICE_TOKEN", "")
    if (
        not expected
        or any(c.isspace() for c in expected)
        or credentials is None
        or len(request.headers.getlist("authorization")) != 1
        or not secrets.compare_digest(
            credentials.credentials.encode(), expected.encode()
        )
    ):
        raise unauthorized()


router = APIRouter(
    prefix="/internal/links",
    tags=["internal"],
    dependencies=[Depends(require_redirect)],
)


class AuthorizeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    password: SecretStr | SkipJsonSchema[None] = None

    @field_validator("password")
    @classmethod
    def reject_null(cls, value: SecretStr | None) -> SecretStr:
        if value is None:
            raise ValueError("Omit password when not supplied.")
        return value


class AuthorizedLink(BaseModel):
    link_id: UUID
    original_url: str


def check_policy(row: sa.RowMapping | None) -> sa.RowMapping:
    if row is None:
        raise ApiError(404, Error(code="link_not_found", message="Ссылка не найдена."))
    state = status(row, row.checked_at)
    if state != "active":
        raise ApiError(
            410, Error(code=f"link_{state}", message="Переход по ссылке недоступен.")
        )
    return row


def check_password(password_hash: str | None, password: SecretStr | None) -> None:
    if password_hash is None:
        return
    if password is None:
        raise ApiError(
            401, Error(code="password_required", message="Для перехода нужен пароль.")
        )
    try:
        hasher.verify(password_hash, password.get_secret_value())
    except VerifyMismatchError:
        raise ApiError(
            401, Error(code="password_invalid", message="Неверный пароль.")
        ) from None


def unavailable() -> ApiError:
    return ApiError(
        503, Error(code="authorize_unavailable", message="Сервис временно недоступен.")
    )


@dataclass(frozen=True)
class VisitBudget:
    request: Request
    deadline: float

    def check_time(self) -> None:
        if monotonic() >= self.deadline:
            raise unavailable()

    def before_commit(self) -> None:
        # A disconnect or timeout here must roll back even a completed UPDATE.
        if anyio.from_thread.run(self.request.is_disconnected):
            raise unavailable()
        self.check_time()


def count_visit(
    conn: sa.Connection, link_id: UUID, budget: VisitBudget
) -> AuthorizedLink:
    """The caller holds the row lock and has checked the current password."""
    budget.check_time()
    c = links.c
    updated = conn.execute(
        links.update()
        .where(
            c.id == link_id,
            c.revoked_at.is_(None),
            sa.or_(c.expires_at.is_(None), c.expires_at > sa.func.clock_timestamp()),
            sa.or_(c.max_uses.is_(None), c.use_count < c.max_uses),
        )
        .values(use_count=c.use_count + 1)
        .returning(c.id, c.original_url)
    ).one_or_none()
    if updated is None:
        # Only time can advance between the policy check and UPDATE under this lock.
        raise ApiError(
            410, Error(code="link_expired", message="Срок действия ссылки истёк.")
        )
    result = AuthorizedLink(link_id=updated.id, original_url=updated.original_url)
    budget.before_commit()
    return result


@router.post(
    "/{short_code}/authorize",
    responses={
        401: {
            "model": Error,
            "description": "unauthorized, password_required, password_invalid",
        },
        404: {"model": Error, "description": "link_not_found"},
        410: {
            "model": Error,
            "description": "link_revoked, link_expired, link_limit_reached",
        },
        422: {"model": ValidationErrorResponse, "description": "validation_error"},
        500: {"model": Error, "description": "internal_error"},
        503: {"model": Error, "description": "authorize_unavailable"},
    },
)
async def authorize(
    short_code: str,
    body: AuthorizeRequest,
    cache: Cache,
    request: Request,
    background: BackgroundTasks,
) -> AuthorizedLink:
    """Разрешить один переход для Redirect. Повторный вызов расходует ещё одно использование."""
    if not re.fullmatch(r"[a-zA-Z0-9]{3,32}", short_code):
        raise ApiError(404, Error(code="link_not_found", message="Ссылка не найдена."))
    budget = VisitBudget(request, monotonic() + AUTHORIZE_SECONDS)
    if body.password is None:
        return await anyio.to_thread.run_sync(
            decide, short_code, body, cache, budget, background
        )

    # Queue before the first DB read. Earlier unlocks may exhaust the limit,
    # so queued requests can skip Argon2 without tying up worker threads.
    slots = request.app.state.unlock_slots
    with anyio.move_on_after(AUTHORIZE_SECONDS) as scope:
        await slots.acquire()
    if scope.cancelled_caught:
        raise unavailable()
    try:
        if await request.is_disconnected():
            raise unavailable()
        return await anyio.to_thread.run_sync(
            decide, short_code, body, cache, budget, background
        )
    finally:
        slots.release()


def decide(
    short_code: str,
    body: AuthorizeRequest,
    cache: Cache,
    budget: VisitBudget,
    background: BackgroundTasks,
) -> AuthorizedLink:
    budget.check_time()
    c = links.c
    policy = sa.select(
        c.id,
        c.password_hash,
        c.revoked_at,
        c.expires_at,
        c.use_count,
        c.max_uses,
        sa.func.clock_timestamp().label("checked_at"),
    ).where(c.short_code == short_code)
    cached_id = cache.lookup(short_code)
    initial = None
    if cached_id is not None:
        # A cached UUID is only a hint. Match both code and UUID under lock.
        with engine().begin() as conn:
            initial = (
                conn.execute(policy.where(c.id == cached_id).with_for_update())
                .mappings()
                .one_or_none()
            )
            if initial is not None and initial.password_hash is None:
                check_policy(initial)
                return count_visit(conn, initial.id, budget)

    if initial is None:
        with engine().connect() as conn:
            initial = conn.execute(policy).mappings().one_or_none()
    initial = check_policy(initial)
    # Argon2 must not hold a connection or block a concurrent revoke.
    budget.check_time()
    check_password(initial.password_hash, body.password)
    budget.check_time()

    with engine().begin() as conn:
        # The owner may have deleted and recreated the same code during verification.
        # Lock the original row before checking the wall clock, even after a lock wait.
        current = (
            conn.execute(policy.where(c.id == initial.id).with_for_update())
            .mappings()
            .one_or_none()
        )
        current = check_policy(current)
        if current.password_hash != initial.password_hash:
            raise ApiError(
                401, Error(code="password_invalid", message="Пароль изменился.")
            )
        result = count_visit(conn, current.id, budget)
    if cached_id != result.link_id:
        background.add_task(cache.remember, short_code, result.link_id)
    return result
