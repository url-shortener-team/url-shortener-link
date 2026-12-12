from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError

from app.errors import ApiError, api_error, server_error, validation_error
from app.routes import router

app = FastAPI(title="Link Service")
app.add_exception_handler(ApiError, api_error)
app.add_exception_handler(RequestValidationError, validation_error)
app.add_exception_handler(Exception, server_error)
app.include_router(router)


@app.get("/health", tags=["health"])
def health() -> dict[str, str]:
    return {"status": "ok"}
