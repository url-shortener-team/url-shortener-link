from uuid import UUID

from app.errors import ApiError
from app.schemas import Error


def current_user_id() -> UUID:
    """Fail closed until the Auth integration supplies a verified owner."""
    raise ApiError(
        401, Error(code="unauthorized", message="Authentication is required.")
    )
