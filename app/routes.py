import os
import secrets
import string
from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID

import sqlalchemy as sa
from fastapi import APIRouter, Depends

from app.auth import current_user_id
from app.cache import Cache
from app.errors import ApiError, invalid
from app.policy import hasher, status
from app.schemas import (
    AnalyticsPeriod,
    Error,
    LinkAnalytics,
    LinkCard,
    LinkCreate,
    LinkSettings,
    ValidationErrorResponse,
    VisitDay,
)
from app.storage import daily_visits, engine, links, owned, try_create

User = Annotated[UUID, Depends(current_user_id)]

router = APIRouter(
    prefix="/api/v1/links",
    tags=["links"],
    responses={
        401: {"model": Error, "description": "unauthorized"},
        422: {
            "model": ValidationErrorResponse,
            "description": "validation_error — ошибки по полям",
        },
        503: {"model": Error, "description": "auth_unavailable"},
        500: {"model": Error, "description": "internal_error"},
    },
)
NOT_FOUND = {
    404: {
        "model": Error,
        "description": "link_not_found — нет ссылки или другой владелец",
    }
}


def generate_code() -> str:
    return "".join(
        secrets.choice(string.ascii_letters + string.digits) for _ in range(8)
    )


def card(row: sa.RowMapping, now: datetime) -> LinkCard:
    base = os.getenv("LINK_PUBLIC_BASE_URL", "http://localhost:8080").rstrip("/")
    return LinkCard(
        id=row.id,
        original_url=row.original_url,
        short_code=row.short_code,
        short_url=f"{base}/{row.short_code}",
        title=row.title,
        created_at=row.created_at,
        expires_at=row.expires_at,
        revoked_at=row.revoked_at,
        max_uses=row.max_uses,
        use_count=row.use_count,
        has_password=row.password_hash is not None,
        status=status(row, now),
    )


def settings(body: LinkSettings, now: datetime) -> dict:
    values = body.model_dump(
        include={"title", "max_uses", "expires_at"}, exclude_unset=True
    )
    if "ttl_seconds" in body.model_fields_set:
        if "expires_at" in values:
            raise invalid("ttl_seconds", "Выбери только один способ задания срока.")
        if body.ttl_seconds is None:
            raise invalid("ttl_seconds", "Для снятия срока передай expires_at: null.")
        try:
            values["expires_at"] = now + timedelta(seconds=body.ttl_seconds)
        except OverflowError:
            raise invalid("ttl_seconds", "Слишком большой срок.") from None
    elif body.expires_at is not None:
        try:
            values["expires_at"] = body.expires_at.astimezone(UTC)
        except OverflowError:
            raise invalid(
                "expires_at", "Дата за пределами допустимого диапазона."
            ) from None
    return values


@router.post(
    "",
    status_code=201,
    responses={409: {"model": Error, "description": "short_code_conflict"}},
)
def create_link(body: LinkCreate, user: User, cache: Cache) -> LinkCard:
    """Создать ссылку. Срок задаётся через ttl_seconds или expires_at."""
    password_hash = (
        hasher.hash(body.password.get_secret_value())
        if body.password is not None
        else None
    )
    now = datetime.now(UTC)
    values = settings(body, now)
    values.update(
        original_url=body.original_url, password_hash=password_hash, created_at=now
    )
    with engine().begin() as conn:
        for _ in range(10):
            row = try_create(
                conn,
                user,
                body.short_code or generate_code(),
                values,
                automatic=body.short_code is None,
            )
            if row is not None:
                break
            if body.short_code is not None:
                raise ApiError(
                    409,
                    Error(
                        code="short_code_conflict",
                        message="Этот короткий код недоступен. Выбери другой.",
                    ),
                )
        else:
            raise ApiError(
                500, Error(code="internal_error", message="Не удалось подобрать код.")
            )
    cache.remember(row.short_code, row.id)
    return card(row, now)


@router.get("")
def list_links(user: User) -> list[LinkCard]:
    with engine().connect() as conn:
        rows = conn.execute(
            sa.select(links)
            .where(links.c.user_id == user)
            .order_by(links.c.created_at.desc(), links.c.id.desc())
        ).mappings()
        now = datetime.now(UTC)
        return [card(row, now) for row in rows]


@router.get("/{id}", responses=NOT_FOUND)
def get_link(id: UUID, user: User) -> LinkCard:
    with engine().connect() as conn:
        return card(owned(conn, user, id), datetime.now(UTC))


@router.get("/{id}/analytics", responses=NOT_FOUND)
def get_analytics(
    id: UUID, user: User, period: AnalyticsPeriod = "7d"
) -> LinkAnalytics:
    """Визиты по дням UTC, включая сегодня. Для all — с даты создания ссылки.

    Доступно владельцу до удаления ссылки. Дни без переходов возвращаются с нулём.
    """
    with engine().connect() as conn:
        link = owned(conn, user, id)
        end = datetime.now(UTC).date() + timedelta(days=1)
        if period == "all":
            start = link.created_at.astimezone(UTC).date()
        else:
            start = end - timedelta(days=7 if period == "7d" else 30)
        counts = daily_visits(conn, id, start, end)

    dates = (start + timedelta(days=i) for i in range((end - start).days))
    return LinkAnalytics(
        period=period,
        total_visits=sum(counts.values()),
        days=[VisitDay(date=day, count=counts.get(day, 0)) for day in dates],
    )


@router.patch(
    "/{id}",
    responses={**NOT_FOUND, 409: {"model": Error, "description": "link_not_active"}},
)
def update_link(id: UUID, body: LinkSettings, user: User, cache: Cache) -> LinkCard:
    """Изменить активную ссылку. null снимает title, expires_at или max_uses."""
    with engine().begin() as conn:
        row = owned(conn, user, id, lock=True)
        now = datetime.now(UTC)
        if status(row, now) != "active":
            raise ApiError(
                409, Error(code="link_not_active", message="Ссылка неактивна.")
            )
        if body.max_uses is not None and body.max_uses < row.use_count:
            raise invalid("max_uses", "Лимит меньше числа уже совершённых переходов.")
        changes = settings(body, now)
        if changes:
            row = (
                conn.execute(
                    links.update()
                    .where(links.c.id == id)
                    .values(**changes)
                    .returning(links)
                )
                .mappings()
                .one()
            )
    if changes:
        cache.invalidate(row.short_code)
    return card(row, now)


@router.post("/{id}/revoke", responses=NOT_FOUND)
def revoke_link(id: UUID, user: User, cache: Cache) -> LinkCard:
    with engine().begin() as conn:
        row = owned(conn, user, id, lock=True)
        now = datetime.now(UTC)
        if row.revoked_at is None:
            row = (
                conn.execute(
                    links.update()
                    .where(links.c.id == id)
                    .values(revoked_at=now)
                    .returning(links)
                )
                .mappings()
                .one()
            )
    cache.invalidate(row.short_code)
    return card(row, now)


@router.delete("/{id}", status_code=204, responses=NOT_FOUND)
def delete_link(id: UUID, user: User, cache: Cache) -> None:
    with engine().begin() as conn:
        row = owned(conn, user, id, lock=True)
        conn.execute(links.delete().where(links.c.id == id))
    cache.invalidate(row.short_code)
