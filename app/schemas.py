from datetime import date, datetime
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import (
    AnyHttpUrl,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    TypeAdapter,
    field_validator,
)
from pydantic.json_schema import SkipJsonSchema

PositiveCount = Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]
Status = Literal["active", "revoked", "expired", "limit_reached"]
AnalyticsPeriod = Literal["7d", "30d", "all"]
http_url = TypeAdapter(AnyHttpUrl)


class LinkSettings(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"not": {"required": ["expires_at", "ttl_seconds"]}},
    )
    title: str | None = None
    expires_at: AwareDatetime | None = None
    ttl_seconds: PositiveCount | SkipJsonSchema[None] = Field(
        default_factory=lambda: None
    )
    max_uses: PositiveCount | None = None

    @field_validator("title")
    @classmethod
    def validate_title(cls, value: str | None) -> str | None:
        if value and "\x00" in value:
            raise ValueError("Недопустимый символ в названии.")
        return value

    @field_validator("expires_at", mode="before")
    @classmethod
    def iso_date(cls, value: object) -> object:
        if value is not None and (
            not isinstance(value, str) or "T" not in value.upper()
        ):
            raise ValueError("Укажи дату и время ISO 8601 с часовым поясом.")
        return value


class LinkCreate(LinkSettings):
    original_url: str = Field(json_schema_extra={"format": "uri"})
    short_code: str | None = Field(default=None, pattern=r"^[A-Za-z0-9]{3,32}$")
    password: SecretStr | None = Field(default=None, min_length=1, max_length=256)

    @field_validator("password")
    @classmethod
    def single_line(cls, value: SecretStr | None) -> SecretStr | None:
        if value and any(c in value.get_secret_value() for c in "\r\n"):
            raise ValueError("Пароль должен помещаться в одну строку.")
        return value

    @field_validator("original_url")
    @classmethod
    def absolute_http(cls, value: str) -> str:
        if any(c.isspace() or ord(c) < 32 or ord(c) == 127 or c == "\\" for c in value):
            raise ValueError("Недопустимые символы в URL.")
        if not urlsplit(value).hostname:
            raise ValueError("Укажи адрес сайта.")
        http_url.validate_python(value)
        return value


class LinkCard(BaseModel):
    id: UUID
    original_url: str
    short_code: str
    short_url: str
    title: str | None
    created_at: datetime
    expires_at: datetime | None
    revoked_at: datetime | None
    max_uses: int | None
    use_count: int
    has_password: bool
    status: Status


class VisitDay(BaseModel):
    date: date
    count: int = Field(ge=0)


class LinkAnalytics(BaseModel):
    period: AnalyticsPeriod
    total_visits: int = Field(ge=0)
    days: list[VisitDay]


class Error(BaseModel):
    code: str
    message: str


class ValidationErrorResponse(Error):
    code: Literal["validation_error"] = "validation_error"
    message: str = "Проверь поля формы."
    fields: dict[str, str]
