"""The bodies of requests: read to a limit and no further, and read as their model or not at all.

What is none gives None, and nothing of what was sent: the service that
asked says it in a word of its own. A key twice, a key the model has not, a
value of another type and a number JSON does not have are each a body of
the wrong shape.
"""

from __future__ import annotations

import json
from typing import Any, Final

from fastapi import Request
from pydantic import BaseModel, ConfigDict

MOST_DIGITS: Final = 20
"""The most digits a stated length is read with."""


class Model(BaseModel):
    """A part of what is sent: no key it does not know, nothing converted, no input in an error."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        allow_inf_nan=False,
        hide_input_in_errors=True,
    )


def _once(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """An object of PAIRS, when no key is given twice."""
    made = dict(pairs)
    if len(made) != len(pairs):
        raise ValueError("a key twice")
    return made


def _no_number(text: str) -> Any:
    raise ValueError("not a JSON number")


def read[M: BaseModel](model: type[M], body: bytes) -> M | None:
    """BODY as MODEL.

    Returns:
        The model; None when BODY is no JSON, has a key twice or a number
        JSON does not have, or is not of the model's shape.
    """
    try:
        json.loads(body, object_pairs_hook=_once, parse_constant=_no_number)
        return model.model_validate_json(body, strict=True)
    except (ValueError, RecursionError):
        # No JSON, JSON nested deeper than it can be read, or not the model's: the errors
        # hold what was sent, a token too, and go no further.
        return None


async def taken(request: Request, most: int) -> bytes | None:
    """A request's body, when it is no larger than MOST bytes.

    Returns:
        The body; None when it is larger, is said to be, or did not come
        whole.
    """
    stated = request.headers.get("content-length", "0")
    body = bytearray()
    # A length of more digits than any size has is none: it is not made a number.
    whole = stated.isascii() and stated.isdigit() and len(stated) <= MOST_DIGITS
    whole = whole and int(stated) <= most
    more = whole
    while more:
        message = await request.receive()
        # Anything but a piece of the body says that the caller went away.
        whole = message["type"] == "http.request"
        body += message.get("body", b"") if whole else b""
        whole = whole and len(body) <= most
        more = whole and bool(message.get("more_body", False))
    return bytes(body) if whole else None
