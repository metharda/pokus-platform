"""What a service asks of the orchestrator: an artifact kept, an event taken.

Both on the orchestrator's socket for services:

- **An artifact** (``PUT /artifacts/<sha256>``): the bytes, named by their
  SHA-256, which the client takes itself. 201 when it is new, 200 when it
  was there already.
- **An event** (``POST /events``): one CloudEvent. 202; an event's ID is
  taken once, and the same again changes nothing.

Any answer but these is none: no answer in time, a connection that broke,
another status. Nothing is tried twice, and what it means that there was
none is for the service to say.
"""

from __future__ import annotations

import asyncio
import hashlib
from typing import Final

import httpx

from potka_core.client import BASE_URL
from potka_core.events import Event, event_json

ARTIFACTS: Final = "/artifacts/"
EVENTS: Final = "/events"
JSON: Final = "application/json"
BYTES: Final = "application/octet-stream"
CLOUDEVENT: Final = "application/cloudevents+json"
MAX_ANSWER: Final = 4096
"""The most bytes of an answer that are read: each is a few dozen."""

STARTED: Final = "started"


def connected(path: str, timeout_s: float) -> httpx.AsyncClient:
    """A client of the orchestrator's socket for services at PATH.

    Its connections have no limit of their own. A run has one call at a
    time, and a call asks one thing at a time, so there are no more of
    them than runs; an approval that is held for hours then keeps no
    artifact and no event of another run waiting for a connection.
    """
    limits = httpx.Limits(max_connections=None, max_keepalive_connections=16)
    return httpx.AsyncClient(
        transport=httpx.AsyncHTTPTransport(uds=path, trust_env=False, limits=limits),
        base_url=BASE_URL,
        timeout=timeout_s,
        trust_env=False,
    )


class Orchestrator:
    """A service's client of the orchestrator."""

    def __init__(self, client: httpx.AsyncClient, timeout_s: float) -> None:
        """Ask through CLIENT.

        Args:
            client: A client of the orchestrator's socket for services.
            timeout_s: The seconds the orchestrator has to take an
                artifact or an event.
        """
        self._client: Final = client
        self._timeout_s: Final = timeout_s

    async def _ask(
        self, method: str, path: str, body: bytes, kind: str, within: float
    ) -> tuple[int, bytes] | None:
        """One request, once: its status and its body, or None when there is no whole answer.

        The answer must be whole WITHIN seconds of the asking, and no
        larger than `MAX_ANSWER`. A redirect is not followed.
        """
        headers = {"content-type": kind, "accept-encoding": "identity"}
        try:
            async with (
                asyncio.timeout(within),
                self._client.stream(
                    method,
                    path,
                    content=body,
                    headers=headers,
                    timeout=within,
                    follow_redirects=False,
                ) as response,
            ):
                if "content-encoding" in response.headers:
                    return None
                taken = bytearray()
                async for block in response.aiter_raw():
                    taken += block
                    if len(taken) > MAX_ANSWER:
                        return None
                return response.status_code, bytes(taken)
        except (httpx.HTTPError, httpx.InvalidURL, httpx.StreamError, TimeoutError, OSError):
            return None

    async def kept(self, content: bytes) -> str | None:
        """Have CONTENT kept as an artifact.

        Returns:
            Its name, the SHA-256 of CONTENT; None for any answer but that
            it was taken or was there already.
        """
        name = hashlib.sha256(content).hexdigest()
        answer = await self._ask("PUT", ARTIFACTS + name, content, BYTES, self._timeout_s)
        if answer is None or answer[0] not in (httpx.codes.CREATED, httpx.codes.OK):
            return None
        return name

    async def took(self, event: Event) -> bool:
        """Have EVENT taken; False for any answer but that it was."""
        answer = await self._ask("POST", EVENTS, event_json(event), CLOUDEVENT, self._timeout_s)
        return answer is not None and answer[0] == httpx.codes.ACCEPTED
