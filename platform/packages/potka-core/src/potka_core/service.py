"""What the services answer that is made from no request, and how each asks what it needs."""

from __future__ import annotations

from collections.abc import Callable
from typing import Final

from fastapi import Request, Response
from fastapi.responses import JSONResponse

NOT_FOUND: Final = "not_found"
NOT_ALLOWED: Final = "method_not_allowed"
BROKEN: Final = "internal_error"
"""What is answered, with 500, when the service itself broke."""

Probe = Callable[[], object]
"""A question to something the service needs, asked in a thread: it
returns when that answers as it should, and raises otherwise."""


def answers(probe: Probe) -> str | None:
    """None when PROBE's side answers as it should; else the kind of the error it ended with."""
    try:
        probe()
    except Exception as error:  # whatever a probe ends with says: not ready
        return type(error).__name__
    return None


def said(detail: str, status: int) -> Callable[[Request, Exception], Response]:
    """An answer of STATUS with the service's own word, whatever the error holds."""

    def answer(request: Request, error: Exception) -> Response:
        return JSONResponse({"detail": detail}, status_code=status)

    return answer
