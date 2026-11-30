"""One error format for every failure.

Every error response has the same body, whatever caused it:

    {"error": {"code": "not_found", "message": "...", "details": [...]}, "request_id": "..."}

`code` is stable and meant for programs. `message` is meant for people.
"""

import logging

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from triage_service.logging_config import request_id_var

logger = logging.getLogger(__name__)

# Codes for errors raised by the framework itself (unknown route, wrong method).
_STATUS_CODES = {404: "not_found", 405: "method_not_allowed"}


class ApiError(Exception):
    def __init__(self, status_code: int, code: str, message: str, details: list | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or []


def error_response(
    status_code: int, code: str, message: str, details: list | None = None
) -> JSONResponse:
    body = {
        "error": {"code": code, "message": message, "details": details or []},
        "request_id": request_id_var.get(),
    }
    headers = {}
    if status_code == 401:
        # HTTP requires a 401 to say how to authenticate.
        headers["WWW-Authenticate"] = "APIKey"
    return JSONResponse(body, status_code=status_code, headers=headers)


def register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def handle_api_error(request: Request, exc: ApiError) -> JSONResponse:
        return error_response(exc.status_code, exc.code, exc.message, exc.details)

    # Registered for Starlette's class, which FastAPI's HTTPException inherits from,
    # so errors raised inside the framework (such as an unknown route) are covered too.
    @app.exception_handler(StarletteHTTPException)
    async def handle_http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = _STATUS_CODES.get(exc.status_code, "http_error")
        return error_response(exc.status_code, code, str(exc.detail))

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        # Keep where the problem is and what it is. Drop the rest (it can echo the input).
        details = [
            {"field": ".".join(str(part) for part in err["loc"]), "problem": err["msg"]}
            for err in exc.errors()
        ]
        return error_response(422, "validation_error", "The request is not valid.", details)
