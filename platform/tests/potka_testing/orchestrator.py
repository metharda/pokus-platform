"""An orchestrator for the executor's tests: its three interfaces on a Unix socket.

It does what the interfaces say, so that the suites of
`potka_testing.suites` pass against it as they must against the real one:
an approval request is held until it is decided, and answered ``timeout``
by itself when its time is over; an artifact is taken under the SHA-256 of
its bytes, once; an event's ID is taken once.

Beside that it can be made to fail, which the real one cannot be asked to:
`faults` names, for an interface, what is done instead of answering.

It speaks HTTP itself, one request a connection, so that a test can have a
connection dropped or left without an answer.

An error of its own, in what it was not asked to do wrong, is kept and
raised when it is left: a test whose orchestrator broke has shown nothing.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from types import TracebackType
from typing import Any, Final, Literal, Self

from potka_core.events import Event
from pydantic import ValidationError

Route = Literal["approval", "artifact", "event"]
Fault = Literal["drop", "silent", "half", "stall", "trickle"] | tuple[int, bytes] | bytes
"""What is done instead of answering: the connection closed at once
(``drop``), no answer ever (``silent``), half an answer and then the
connection closed (``half``), an answer's head and then nothing while the
connection stays open (``stall``), a whole and good answer one byte every
fifth of a second (``trickle``), a status with a body, or the bytes to
send as they are."""

APPROVAL_KEYS: Final = frozenset({"run_id", "tool_call", "tool", "args", "meta", "risk", "rule_id"})
RISKS: Final = ("low", "medium", "high")
ULID_RE: Final = re.compile(r"[0-7][0-9A-HJKMNP-TV-Z]{25}")
WORD_RE: Final = re.compile(r"[a-z][a-z0-9_]{0,62}")
REASONS: Final[Mapping[int, str]] = {
    200: "OK",
    201: "Created",
    202: "Accepted",
    301: "Moved Permanently",
    404: "Not Found",
    422: "Unprocessable Content",
    500: "Internal Server Error",
}
MAX_BODY: Final = 64 * 1024 * 1024


def _asked(request: Mapping[str, Any]) -> bool:
    """Whether the values of an approval request are of the forms that were agreed."""
    number = request["tool_call"]
    return (
        isinstance(request["run_id"], str)
        and ULID_RE.fullmatch(request["run_id"]) is not None
        and type(number) is int
        and number >= 1
        and all(
            isinstance(request[key], str) and WORD_RE.fullmatch(request[key]) is not None
            for key in ("tool", "rule_id")
        )
        and isinstance(request["args"], dict)
        and isinstance(request["meta"], dict)
        and request["risk"] in RISKS
    )


def answer(status: int, body: bytes = b"", headers: Mapping[str, str] | None = None) -> bytes:
    """A whole HTTP answer."""
    lines = [f"HTTP/1.1 {status} {REASONS.get(status, 'Status')}"]
    said = {"content-length": str(len(body)), "connection": "close", **(headers or {})}
    lines += [f"{name}: {value}" for name, value in said.items()]
    return "\r\n".join(lines).encode("ascii") + b"\r\n\r\n" + body


class FakeOrchestrator:
    """The orchestrator's side of the three interfaces.

    Attributes:
        socket: Where it listens.
        approval_timeout_s: After how long it answers an approval request
            ``timeout`` by itself.
        faults: What is done instead of answering, by interface.
        requests: Every request that arrived: its method and its path.
        approvals: The approval requests it took, in order.
        artifacts: The artifacts it holds, by their SHA-256.
        keeps: Called with the name and the content of every artifact
            that is new, before it is answered: where a test's database
            gets the artifact's row, as the orchestrator's does.
        taken: The events it took, in order, each ID once.
        abandoned: How many held approval requests their asker gave up.
        headers: The headers of each request, by interface, their names
            in lowercase.
        errors: What went wrong in it that no test asked for.
    """

    def __init__(self, directory: Path, approval_timeout_s: float = 30.0) -> None:
        """Listen in DIRECTORY once entered."""
        self.socket: Final = str(directory / "orch.sock")
        self.approval_timeout_s = approval_timeout_s
        self.faults: dict[Route, Fault] = {}
        self.requests: list[tuple[str, str]] = []
        self.approvals: list[dict[str, Any]] = []
        self.artifacts: dict[str, bytes] = {}
        self.keeps: Callable[[str, bytes], None] | None = None
        self.taken: list[Event] = []
        self.abandoned = 0
        self.headers: dict[Route, list[Mapping[str, str]]] = {
            "approval": [],
            "artifact": [],
            "event": [],
        }
        self.errors: list[Exception] = []
        self._decisions: dict[int, asyncio.Future[str]] = {}
        self._over: set[int] = set()
        self._server: asyncio.Server | None = None
        self._serving: set[asyncio.Task[None]] = set()

    async def __aenter__(self) -> Self:
        """Start listening."""
        self._server = await asyncio.start_unix_server(self._connected, path=self.socket)
        return self

    async def __aexit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        at: TracebackType | None,
    ) -> None:
        """Stop, and end every request still held.

        Raises:
            AssertionError: Something went wrong in it that no test asked
                for.
        """
        assert self._server is not None
        self._server.close()
        for task in list(self._serving):
            task.cancel()
        await asyncio.gather(*self._serving, return_exceptions=True)
        # A connection that is none of the requests it ends would hold the test without end.
        await asyncio.wait_for(self._server.wait_closed(), 20)
        if self.errors:
            raise AssertionError(f"the orchestrator of the tests broke: {self.errors!r}")

    # What a suite needs of the other side.

    async def decide(self, tool_call: int, decision: str) -> None:
        """Decide the approval request of the call TOOL_CALL.

        A request that has not come yet is decided when it comes; one
        that is over, answered or given up by its asker, is no one's, and
        the decision with it.
        """
        if tool_call in self._over:
            return
        slot = self._decision(tool_call)
        if not slot.done():
            slot.set_result(decision)

    def _decision(self, tool_call: int) -> asyncio.Future[str]:
        if tool_call not in self._decisions:
            self._decisions[tool_call] = asyncio.get_running_loop().create_future()
        return self._decisions[tool_call]

    async def approval_requests(self) -> list[dict[str, Any]]:
        """The approval requests that were taken, in order."""
        return list(self.approvals)

    async def artifact(self, sha256: str) -> bytes | None:
        """The artifact of that name, or None."""
        return self.artifacts.get(sha256)

    async def events(self) -> list[Event]:
        """The events that were taken, in order."""
        return list(self.taken)

    # The server.

    def _connected(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.ensure_future(self._serve(reader, writer))
        self._serving.add(task)
        task.add_done_callback(self._serving.discard)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            request_line, *lines = head.decode("latin-1").split("\r\n")
            method, path, _ = request_line.split(" ")
            headers = {
                name.strip().lower(): value.strip()
                for name, _, value in (line.partition(":") for line in lines if line)
            }
            length = int(headers.get("content-length", "0"))
            assert length <= MAX_BODY
            body = await reader.readexactly(length)
            self.requests.append((method, path))
            said = await self._route(method, path, headers, body, reader, writer)
            if said is not None:
                writer.write(said)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            # The other side went away, as some tests have it do.
            pass
        except Exception as error:
            # Its own error would look like a dropped connection, which a test may expect.
            self.errors.append(error)
        finally:
            writer.close()

    async def _route(
        self,
        method: str,
        path: str,
        headers: Mapping[str, str],
        body: bytes,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> bytes | None:
        route: Route
        if (method, path) == ("POST", "/approval-requests"):
            route = "approval"
        elif method == "PUT" and path.startswith("/artifacts/"):
            route = "artifact"
        elif (method, path) == ("POST", "/events"):
            route = "event"
        else:
            return answer(404)
        self.headers[route].append(dict(headers))
        fault = self.faults.get(route)
        if fault == "drop":
            return None
        if fault == "stall":
            writer.write(b"HTTP/1.1 200 OK\r\ncontent-length: 24\r\n\r\n")
            await writer.drain()
        if fault in ("silent", "stall"):
            await asyncio.Event().wait()
        if fault == "trickle":
            status = {"approval": 200, "artifact": 201, "event": 202}[route]
            for byte in answer(status, b'{"decision": "approved"}'):
                writer.write(bytes([byte]))
                await writer.drain()
                await asyncio.sleep(0.2 if byte in b'{}:" ' else 0)
            return None
        if fault == "half":
            return answer(200, b'{"decision": "approved"}')[:-9]
        if isinstance(fault, tuple):
            return answer(*fault)
        if isinstance(fault, bytes):
            return fault
        if route == "approval":
            return await self._approval(body, reader)
        if route == "artifact":
            return self._artifact(path.removeprefix("/artifacts/"), body)
        return self._event(body)

    async def _approval(self, body: bytes, reader: asyncio.StreamReader) -> bytes | None:
        try:
            request = json.loads(body)
        except ValueError:
            return answer(422)
        if not isinstance(request, dict) or set(request) != APPROVAL_KEYS or not _asked(request):
            return answer(422)
        self.approvals.append(request)
        number: int = request["tool_call"]
        decided = self._decision(number)
        gone = asyncio.ensure_future(reader.read(1))
        either: set[asyncio.Future[Any]] = {decided, gone}
        try:
            await asyncio.wait(
                either, timeout=self.approval_timeout_s, return_when=asyncio.FIRST_COMPLETED
            )
            if decided.done():
                return answer(200, json.dumps({"decision": decided.result()}).encode())
            if gone.done():
                # Whoever asked is gone: nothing is decided for no one.
                self.abandoned += 1
                return None
            return answer(200, b'{"decision": "timeout"}')
        finally:
            gone.cancel()
            # The request is over: a decision that comes now is no one's.
            self._decisions.pop(number, None)
            self._over.add(number)

    def _artifact(self, name: str, body: bytes) -> bytes:
        if hashlib.sha256(body).hexdigest() != name:
            return answer(422)
        if name in self.artifacts:
            return answer(200)
        if self.keeps is not None:
            self.keeps(name, body)
        self.artifacts[name] = body
        return answer(201)

    def _event(self, body: bytes) -> bytes:
        try:
            event = Event.model_validate_json(body)
        except ValidationError:
            return answer(422)
        if all(event.id != known.id for known in self.taken):
            self.taken.append(event)
        return answer(202)
