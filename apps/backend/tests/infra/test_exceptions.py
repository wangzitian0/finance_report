from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from src import platform as platform_pkg
from src.platform import (
    BadGatewayError,
    BaseAppException,
    ConflictError,
    ContentTooLargeError,
    DomainError,
    ForbiddenError,
    GatewayTimeoutError,
    InternalServiceError,
    PreconditionFailedError,
    ResourceNotFoundError,
    ServiceUnavailableError,
    TooManyRequestsError,
    UnauthorizedError,
    ValidationFailedError,
)

pytestmark = pytest.mark.no_db


class TestBaseAppException:
    def test_base_app_exception_fields_and_raise(self) -> None:
        default_exc = BaseAppException(error_id="ERR_003", message="error")
        assert isinstance(default_exc, Exception) and (default_exc.error_id, default_exc.status_code) == (
            "ERR_003",
            500,
        )
        with pytest.raises(BaseAppException) as exc_info:
            raise BaseAppException(error_id="ERR_004", message="raised!", status_code=422)
        assert (exc_info.value.error_id, exc_info.value.status_code, exc_info.value.message, str(exc_info.value)) == (
            "ERR_004",
            422,
            "raised!",
            "raised!",
        )
