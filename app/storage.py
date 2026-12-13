import os
from datetime import UTC, date, datetime, time
from functools import lru_cache
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert

from app.errors import ApiError
from app.schemas import Error

metadata = sa.MetaData(schema="links")
links = sa.Table(
    "links",
    metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("user_id", sa.Uuid),
    sa.Column("original_url", sa.Text),
    sa.Column("short_code", sa.String(32, collation="C")),
    sa.Column("title", sa.Text),
    sa.Column("created_at", sa.DateTime(timezone=True)),
    sa.Column("expires_at", sa.DateTime(timezone=True)),
    sa.Column("revoked_at", sa.DateTime(timezone=True)),
    sa.Column("max_uses", sa.BigInteger),
    sa.Column("use_count", sa.BigInteger),
    sa.Column("password_hash", sa.Text),
)
reservations = sa.Table(
    "short_code_reservations",
    metadata,
    sa.Column("short_code", sa.String(32, collation="C"), primary_key=True),
    sa.Column("user_id", sa.Uuid),
)


@lru_cache
def engine() -> sa.Engine:
    return sa.create_engine(
        os.environ["LINK_DATABASE_URL"],
        pool_pre_ping=True,
        hide_parameters=True,
        connect_args={"options": "-c timezone=UTC"},
    )


def owned(
    conn: sa.Connection, user_id: UUID, link_id: UUID, *, lock: bool = False
) -> sa.RowMapping:
    query = sa.select(links).where(links.c.user_id == user_id, links.c.id == link_id)
    if lock:
        query = query.with_for_update()
    row = conn.execute(query).mappings().one_or_none()
    if row is None:
        raise ApiError(404, Error(code="link_not_found", message="Ссылка не найдена."))
    return row


def try_create(
    conn: sa.Connection, user_id: UUID, code: str, values: dict, *, automatic: bool
) -> sa.RowMapping | None:
    # A competing insert waits for the first transaction. Reservations never change owners.
    reserved = conn.scalar(
        insert(reservations)
        .values(short_code=code, user_id=user_id)
        .on_conflict_do_nothing(index_elements=["short_code"])
        .returning(reservations.c.user_id)
    )
    if reserved is None:
        if automatic:
            return None
        owner = conn.scalar(
            sa.select(reservations.c.user_id).where(reservations.c.short_code == code)
        )
        if owner != user_id:
            return None
    return (
        conn.execute(
            insert(links)
            .values(id=uuid4(), user_id=user_id, short_code=code, **values)
            .on_conflict_do_nothing(index_elements=["short_code"])
            .returning(links)
        )
        .mappings()
        .one_or_none()
    )


visits = sa.Table(
    "link_visits",
    metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("event_id", sa.Uuid, nullable=False, unique=True),
    sa.Column("link_id", sa.Uuid, nullable=False),
    sa.Column("visited_at", sa.DateTime(timezone=True), nullable=False),
)


def daily_visits(
    conn: sa.Connection, link_id: UUID, start: date, end: date
) -> dict[date, int]:
    day = sa.cast(sa.func.timezone("UTC", visits.c.visited_at), sa.Date).label("day")
    query = (
        sa.select(day, sa.func.count())
        .where(
            visits.c.link_id == link_id,
            visits.c.visited_at >= datetime.combine(start, time.min, UTC),
            visits.c.visited_at < datetime.combine(end, time.min, UTC),
        )
        .group_by(day)
    )
    return {day: count for day, count in conn.execute(query)}


def record_visit(event_id: UUID, link_id: UUID, visited_at: datetime) -> None:
    with engine().begin() as conn:
        # Synchronize with physical deletion. A late event must never be attached
        # to a new link that reused the same short code.
        present = conn.scalar(
            sa.select(links.c.id)
            .where(links.c.id == link_id)
            .with_for_update(read=True, key_share=True)
        )
        if present is None:
            return
        conn.execute(
            insert(visits)
            .values(
                id=uuid4(), event_id=event_id, link_id=link_id, visited_at=visited_at
            )
            .on_conflict_do_nothing(index_elements=["event_id"])
        )
