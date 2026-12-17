from collections.abc import AsyncIterator
from contextlib import aclosing, asynccontextmanager

import anyio
import httpx2
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError

from app.authorize import router as internal_router
from app.cache import LinkCache
from app.errors import ApiError, api_error, server_error, validation_error
from app.routes import router
from app.visit_consumer import visit_consumer


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    with httpx2.Client(timeout=2.0, follow_redirects=False, trust_env=False) as client:
        app.state.auth_client = client
        app.state.unlock_slots = anyio.Semaphore(2)
        async with aclosing(LinkCache()) as cache, visit_consumer():
            app.state.link_cache = cache
            yield


app = FastAPI(title="Link Service", lifespan=lifespan)
app.add_exception_handler(ApiError, api_error)
app.add_exception_handler(RequestValidationError, validation_error)
app.add_exception_handler(Exception, server_error)
app.include_router(router)
app.include_router(internal_router)


@app.get("/health", tags=["health"])
def health() -> dict[str, str]:
    return {"status": "ok"}
