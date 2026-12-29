"""The request ID belongs to a single invocation, never to a session or prompt."""
import re
from contextlib import contextmanager
from contextvars import ContextVar

from starlette.datastructures import Headers

REQUEST_ID = "X-WMS-Request-Id"
_request: ContextVar[str | None] = ContextVar("wms_request", default=None)


def _normalize(value: str | None) -> str | None:
    if not isinstance(value, str) or not re.fullmatch("[0-9a-fA-F]{32}", value) or value == "0" * 32:
        return None
    return value.lower()


def read_request(headers: Headers) -> str | None:
    values = headers.getlist(REQUEST_ID)
    return _normalize(values[0]) if len(values) == 1 else None


@contextmanager
def request_context(value: str | None):
    token = _request.set(_normalize(value))
    try:
        yield
    finally:
        _request.reset(token)


def tool_headers() -> dict[str, str]:
    current = _request.get()
    return {REQUEST_ID: current} if current else {}
