"""Requires a private test broker and PostgreSQL. Never use a shared queue."""

import asyncio
import json
import os
from datetime import datetime
from uuid import uuid4, uuid7

import aio_pika
import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from app.main import app
from app.storage import engine, links, visits


def test_delivery_and_dead_letter(monkeypatch):
    port = os.getenv("LINK_TEST_RABBITMQ_PORT")
    dsn = os.getenv("LINK_API_TEST_DATABASE_URL")
    if not port or not dsn:
        pytest.skip("Set LINK_TEST_RABBITMQ_PORT and LINK_API_TEST_DATABASE_URL")
    monkeypatch.setenv("LINK_DATABASE_URL", dsn)
    monkeypatch.setenv("RABBITMQ_HOST", "127.0.0.1")
    monkeypatch.setenv("RABBITMQ_PORT", port)
    monkeypatch.setenv("RABBITMQ_USER", "link_test")
    monkeypatch.setenv("RABBITMQ_PASSWORD", "link_test")
    monkeypatch.setenv("RABBITMQ_VHOST", "/")
    command.upgrade(Config("alembic.ini"), "head")
    engine.cache_clear()
    link_id = uuid4()
    deleted_id = uuid4()
    event_id = uuid7()
    when = "2026-12-09T12:34:56.789Z"
    try:
        with engine().begin() as conn:
            for uid in (link_id, deleted_id):
                conn.execute(
                    links.insert().values(
                        id=uid,
                        user_id=uuid4(),
                        original_url="https://example.org",
                        short_code=uuid4().hex,
                        use_count=1,
                    )
                )
            conn.execute(links.delete().where(links.c.id == deleted_id))
        with TestClient(app) as client:
            assert client.get("/health").status_code == 200
            asyncio.run(
                publish_and_wait(int(port), link_id, deleted_id, event_id, when)
            )
        with engine().connect() as conn:
            row = conn.execute(
                sa.select(visits).where(visits.c.link_id == link_id)
            ).one()
            assert row.event_id == event_id
            assert row.visited_at == datetime.fromisoformat(when)
            assert (
                conn.scalar(sa.select(links.c.use_count).where(links.c.id == link_id))
                == 1
            )
            assert (
                conn.scalar(
                    sa.select(visits.c.id).where(visits.c.link_id == deleted_id)
                )
                is None
            )
    finally:
        engine().dispose()
        engine.cache_clear()


async def publish_and_wait(port, link_id, deleted_id, event_id, when):
    async with await aio_pika.connect(
        host="127.0.0.1", port=port, login="link_test", password="link_test", timeout=5
    ) as conn:
        channel = await conn.channel()
        exchange = await channel.declare_exchange("link.events", "topic", durable=True)
        dlq = await channel.get_queue("link-service.visits.dlq")
        event = dict(
            schema_version=1,
            event_id=str(event_id),
            link_id=str(link_id),
            visited_at=when,
        )
        late = event | {"link_id": str(deleted_id), "event_id": str(uuid7())}
        bad = event | {"schema_version": 2, "event_id": str(uuid7())}
        for payload in (event, event, late, bad):
            await exchange.publish(
                aio_pika.Message(
                    json.dumps(payload).encode(),
                    content_type="application/json",
                    delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                    message_id=payload["event_id"],
                ),
                routing_key="link.visited",
                mandatory=True,
                timeout=5,
            )
        # With prefetch=1, seeing the final invalid message in the DLQ means the
        # preceding deliveries were settled, including the duplicate.
        async with asyncio.timeout(15):
            async with dlq.iterator() as messages:
                failed = await anext(messages)
                assert json.loads(failed.body) == bad
                assert failed.headers["x-death"][0]["reason"] == "rejected"
                await failed.ack()
