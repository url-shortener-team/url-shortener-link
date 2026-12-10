import os
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

ROOT = Path(__file__).resolve().parents[1]


def test_initial_postgresql_migration(monkeypatch: pytest.MonkeyPatch) -> None:
    dsn = os.environ.get("LINK_MIGRATION_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip(
            "Set LINK_MIGRATION_TEST_DATABASE_URL to use a clean test database."
        )
    monkeypatch.setenv("LINK_DATABASE_URL", dsn)
    engine = create_engine(dsn)
    try:
        before = inspect(engine)
        old_schemas = set(before.get_schema_names())
        assert "links" not in old_schemas, "Use a fresh migration test database."
        public_tables = set(before.get_table_names(schema="public"))

        config = Config(str(ROOT / "alembic.ini"))
        command.upgrade(config, "head")
        command.upgrade(config, "head")

        after = inspect(engine)
        assert set(after.get_schema_names()) == old_schemas | {"links"}
        assert set(after.get_table_names(schema="public")) == public_tables
        assert set(after.get_table_names(schema="links")) == {
            "alembic_version",
            "links",
            "link_visits",
            "short_code_reservations",
        }

        link_id, user_id = uuid4(), uuid4()
        link_sql = text(
            "INSERT INTO links.links (id, user_id, original_url, short_code) "
            "VALUES (:id, :user, 'https://example.com', :code)"
        )
        reservation_sql = text(
            "INSERT INTO links.short_code_reservations (short_code, user_id) "
            "VALUES (:code, :user)"
        )
        visit_sql = text(
            "INSERT INTO links.link_visits (id, event_id, link_id, visited_at) "
            "VALUES (:id, :event, :link, now())"
        )
        with engine.begin() as conn:
            assert conn.scalar(
                text("SELECT version_num FROM links.alembic_version")
            ) == ("0001_create_link_tables")
            for code, id_ in [("Demo", link_id), ("demo", uuid4())]:
                conn.execute(link_sql, {"id": id_, "user": user_id, "code": code})
                conn.execute(reservation_sql, {"code": code, "user": user_id})

            with (
                pytest.raises(IntegrityError, match="uq_links_short_code"),
                conn.begin_nested(),
            ):
                conn.execute(link_sql, {"id": uuid4(), "user": user_id, "code": "Demo"})
            with (
                pytest.raises(IntegrityError, match="pk_short_code_reservations"),
                conn.begin_nested(),
            ):
                conn.execute(reservation_sql, {"code": "Demo", "user": uuid4()})

            for column, value, constraint in [
                ("max_uses", 0, "ck_links_max_uses_positive"),
                ("use_count", -1, "ck_links_use_count_nonnegative"),
            ]:
                with (
                    pytest.raises(IntegrityError, match=constraint),
                    conn.begin_nested(),
                ):
                    conn.execute(
                        text(
                            f"UPDATE links.links SET {column} = :value WHERE id = :id"
                        ),
                        {"value": value, "id": link_id},
                    )

            event_id = uuid4()
            conn.execute(visit_sql, {"id": uuid4(), "event": event_id, "link": link_id})
            with (
                pytest.raises(IntegrityError, match="uq_link_visits_event_id"),
                conn.begin_nested(),
            ):
                conn.execute(
                    visit_sql, {"id": uuid4(), "event": event_id, "link": link_id}
                )

            conn.execute(
                text("DELETE FROM links.links WHERE id = :id"), {"id": link_id}
            )
            assert conn.scalar(text("SELECT count(*) FROM links.link_visits")) == 0
            owner = conn.scalar(
                text(
                    "SELECT user_id FROM links.short_code_reservations WHERE short_code = 'Demo'"
                )
            )
            assert owner == user_id
            assert (
                conn.scalar(
                    text("SELECT count(*) FROM links.links WHERE short_code = 'demo'")
                )
                == 1
            )
    finally:
        engine.dispose()
