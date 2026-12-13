import asyncio
import logging
import os
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import datetime
from uuid import UUID

import aio_pika
from aio_pika.abc import AbstractChannel, AbstractIncomingMessage, AbstractQueue
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy.exc import SQLAlchemyError

from app.storage import record_visit

logger = logging.getLogger(__name__)

EXCHANGE = "link.events"
ROUTING_KEY = "link.visited"
QUEUE = "link-service.visits"
DLX = "link-service.visits.dlx"
DLQ = "link-service.visits.dlq"
RETRY_DELAYS = (0.25, 1.0)


class Visit(BaseModel):
    model_config = ConfigDict(strict=True, hide_input_in_errors=True)
    schema_version: int = Field(ge=1, le=1)
    event_id: UUID
    link_id: UUID
    visited_at: datetime

    @field_validator("visited_at", mode="before")
    @classmethod
    def utc_milliseconds(cls, value: object) -> datetime:
        if not isinstance(value, str) or not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}(Z|\+00:00)",
            value,
        ):
            raise ValueError("Expected RFC 3339 UTC timestamp with milliseconds")
        return datetime.fromisoformat(value)


async def declare_queue(channel: AbstractChannel) -> AbstractQueue:
    events = await channel.declare_exchange(
        EXCHANGE, aio_pika.ExchangeType.TOPIC, durable=True
    )
    dead = await channel.declare_exchange(
        DLX, aio_pika.ExchangeType.DIRECT, durable=True
    )
    failed = await channel.declare_queue(DLQ, durable=True)
    await failed.bind(dead, routing_key=DLQ)
    queue = await channel.declare_queue(
        QUEUE,
        durable=True,
        arguments={
            "x-dead-letter-exchange": DLX,
            "x-dead-letter-routing-key": DLQ,
        },
    )
    await queue.bind(events, routing_key=ROUTING_KEY)
    return queue


async def handle_visit(message: AbstractIncomingMessage) -> None:
    # Keep one delivery unacknowledged during retries. Never republish or requeue in a loop.
    for attempt in range(len(RETRY_DELAYS) + 1):
        try:
            event = Visit.model_validate_json(message.body)
            await asyncio.to_thread(
                record_visit, event.event_id, event.link_id, event.visited_at
            )
        except (ValidationError, SQLAlchemyError) as error:
            logger.warning(
                "Visit processing failed (attempt %d, %s)",
                attempt + 1,
                type(error).__name__,
            )
            if attempt == len(RETRY_DELAYS):
                await message.reject(requeue=False)
                return
            await asyncio.sleep(RETRY_DELAYS[attempt])
        else:
            # record_visit has left engine.begin(), including COMMIT.
            await message.ack()
            return


async def consume(settings: dict, subscribed: asyncio.Event) -> None:
    while True:
        try:
            async with await aio_pika.connect(
                **settings, timeout=5, heartbeat=30
            ) as connection:
                channel = await connection.channel()
                await channel.set_qos(prefetch_count=1)
                queue = await declare_queue(channel)
                async with queue.iterator() as messages:
                    subscribed.set()
                    logger.info("Subscribed to %s", QUEUE)
                    async for message in messages:
                        await handle_visit(message)
        except aio_pika.exceptions.CONNECTION_EXCEPTIONS as exc:
            logger.warning("Visit consumer disconnected (%s)", type(exc).__name__)
        await asyncio.sleep(3)


@asynccontextmanager
async def visit_consumer() -> AsyncIterator[None]:
    host = os.getenv("RABBITMQ_HOST")
    if not host:
        yield
        return
    if not all(
        os.getenv(name)
        for name in ("RABBITMQ_USER", "RABBITMQ_PASSWORD", "LINK_DATABASE_URL")
    ):
        raise ValueError(
            "Set RABBITMQ_USER, RABBITMQ_PASSWORD and LINK_DATABASE_URL for visits"
        )
    settings = dict(
        host=host,
        port=int(os.getenv("RABBITMQ_PORT", "5672")),
        login=os.environ["RABBITMQ_USER"],
        password=os.environ["RABBITMQ_PASSWORD"],
        virtualhost=os.getenv("RABBITMQ_VHOST", "/"),
    )
    subscribed = asyncio.Event()
    task = asyncio.create_task(consume(settings, subscribed), name="link-visits")
    try:
        # Give the binding a chance to exist before accepting the first redirect.
        try:
            await asyncio.wait_for(subscribed.wait(), timeout=5)
        except TimeoutError:
            logger.warning("RabbitMQ subscription pending, starting HTTP API")
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
