"""The bodies of requests: to their limit, and as their model or not at all."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import Request
from potka_core.bodies import Model, read, taken
from pydantic import JsonValue

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class Asked(Model):
    """A request of the tests."""

    name: str
    count: int = 0
    share: float = 0.0
    any: JsonValue = None


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"{",
        b"[]",
        b'"web"',
        b'{"name": "web", "name": "db"}',
        b'{"name": "web", "more": 1}',
        b'{"count": 1}',
        b'{"name": 1}',
        b'{"name": "web", "count": "1"}',
        b'{"name": "web", "count": true}',
        b'{"name": "web", "share": NaN}',
        b'{"name": "web", "share": Infinity}',
        b'{"name": "web", "share": 1e999}',
        b'{"name": "web", "any": [NaN]}',
        b'{"name": "web", "any": {"a": 1, "a": 1}}',
        b'{"name": "\xff"}',
        b'{"name": "web"} {}',
        b"[" * 100_000,
    ],
)
def test_a_body_that_is_not_the_model_s_is_none(body: bytes) -> None:
    assert read(Asked, body) is None


def test_a_body_of_the_model_s_shape_is_read() -> None:
    assert read(Asked, b'{"name": "web", "count": 2}') == Asked(name="web", count=2)


async def asks(
    pieces: list[dict[str, Any]], most: int, *lengths: bytes
) -> tuple[bytes | None, int]:
    """What `taken` gives for a request that sends PIECES, and how many of them it took."""
    left = list(pieces)

    async def receive() -> dict[str, Any]:
        return left.pop(0) if left else {"type": "http.disconnect"}

    headers = [(b"content-length", length) for length in lengths]
    request = Request({"type": "http", "method": "POST", "headers": headers}, receive)
    return await taken(request, most), len(pieces) - len(left)


def piece(body: bytes, *, more: bool = False) -> dict[str, Any]:
    return {"type": "http.request", "body": body, "more_body": more}


async def test_a_body_is_taken_to_its_limit_and_no_further() -> None:
    assert await asks([piece(b"12345")], 5) == (b"12345", 1)
    assert await asks([piece(b"123", more=True), piece(b"45")], 5) == (b"12345", 2)
    assert await asks([piece(b"123456")], 5) == (None, 1)
    endless = [piece(b"123", more=True)] * 9
    assert await asks(endless, 5) == (None, 2)
    # Said to be larger than the limit, or in no number a size has: nothing of it is read.
    for length in (b"6", b"+5", b"-1", b"1e0", b"", b"\xb2", b"0" * 20 + b"5", b"9" * 5000):
        assert await asks([piece(b"12345")], 5, length) == (None, 0), length
    assert await asks([piece(b"12345")], 5, b"5".zfill(20)) == (b"12345", 1)


async def test_a_body_that_did_not_come_whole_is_none() -> None:
    assert await asks([piece(b"123", more=True)], 5) == (None, 1)
    assert await asks([], 5) == (None, 0)
