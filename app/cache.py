"""Short-code lookup hints. Only PostgreSQL can authorize a visit."""

import asyncio
import logging
import os
from typing import Annotated
from uuid import UUID

from anyio import from_thread
from fastapi import Depends, Request
from redis import RedisError
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

logger = logging.getLogger(__name__)
TTL_SECONDS = 300
TIMEOUT_SECONDS = 0.05


class LinkCache:
    def __init__(self) -> None:
        host = os.getenv("REDIS_HOST")
        self.client = None
        if host:
            self.client = Redis(
                host=host,
                port=int(os.getenv("REDIS_PORT", "6379")),
                password=os.getenv("REDIS_PASSWORD") or None,
                socket_connect_timeout=TIMEOUT_SECONDS,
                socket_timeout=TIMEOUT_SECONDS,
                retry=Retry(NoBackoff(), 0),
            )

    async def aclose(self) -> None:
        if self.client is not None:
            await self.client.aclose()

    async def _execute(self, command: str, *args):
        try:
            # Include DNS resolution when a stopped container loses its Docker name.
            async with asyncio.timeout(TIMEOUT_SECONDS):
                return await self.client.execute_command(command, *args)
        except (RedisError, OSError) as exc:
            logger.warning("Link cache %s failed (%s)", command, type(exc).__name__)
            return None

    def _command(self, command: str, code: str, *args):
        if self.client is None:
            return None
        # FastAPI runs our synchronous database routes in AnyIO worker threads.
        return from_thread.run(self._execute, command, f"link:code:{code}", *args)

    def lookup(self, code: str) -> UUID | None:
        value = self._command("GET", code)
        try:
            return UUID(value.decode("ascii")) if value is not None else None
        except ValueError:
            logger.warning("Invalid link ID in cache")
            return None

    def remember(self, code: str, link_id: UUID) -> None:
        self._command("SET", code, str(link_id), "EX", TTL_SECONDS)

    def invalidate(self, code: str) -> None:
        self._command("DEL", code)


async def link_cache(request: Request) -> LinkCache:
    return request.app.state.link_cache


Cache = Annotated[LinkCache, Depends(link_cache)]
