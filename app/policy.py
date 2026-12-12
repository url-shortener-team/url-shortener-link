from datetime import datetime

import sqlalchemy as sa
from argon2 import PasswordHasher

from app.schemas import Status

hasher = PasswordHasher()


def status(row: sa.RowMapping, now: datetime) -> Status:
    if row.revoked_at is not None:
        return "revoked"
    if row.expires_at is not None and row.expires_at <= now:
        return "expired"
    if row.max_uses is not None and row.use_count >= row.max_uses:
        return "limit_reached"
    return "active"
