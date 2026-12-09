"""The non-stream HTTP error response: the same {error_code, message} envelope as tool errors."""
from __future__ import annotations

from fastapi.responses import JSONResponse

from agentic.core.error_codes import ApiErrorCode
from agentic.core.utils import error_body


def error_response(status: int, code: ApiErrorCode, message: str) -> JSONResponse:
    return JSONResponse(error_body(code, message), status_code=status)
