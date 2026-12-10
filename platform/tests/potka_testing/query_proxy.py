"""A query proxy for the executor's tests: the two range queries on a Unix socket.

It answers a range query of logs and one of metrics from what a test said
was collected, in the stores' own forms of an answer, and keeps every
query it was asked, so that a test can show what each one holds. Whatever
else is asked of it is refused with 403, as the real one refuses whatever
is no query.

It does not read a query as a store does. Of a query it reads one thing:
the run the query is held to, by the run's filter in its place. In a
query of logs that is right after the selector, the run and then the
node; in a query of metrics it is first in the query's one selector. What
was collected is kept by run, and a query is answered with its run's
entries or samples, whatever else it says after the filter. A query whose
filter is missing, stands elsewhere or is named twice is answered with
400 and kept in `unfiltered`.

The forms of its answers are written from the stores' descriptions of
their HTTP interfaces and were not recorded from a host.

Beside that it can be made to fail: `faults` names, for a store, what is
done instead of answering. An error of its own is kept and raised when it
is left.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Final, Literal, Self
from urllib.parse import parse_qsl, urlsplit

from potka_testing.orchestrator import answer

Store = Literal["logs", "metrics"]
Fault = Literal["drop", "silent", "half", "stall", "drip"] | tuple[int, bytes] | bytes
"""What is done instead of answering: the connection closed at once
(``drop``), no answer ever (``silent``), half an answer and then the
connection closed (``half``), an answer's head and then nothing while the
connection stays open (``stall``), an answer's head and then a byte of
its body every `DRIP_S` seconds without an end (``drip``), a status with
a body, or the bytes to send as they are."""
DRIP_S: Final = 0.2

PATHS: Final[Mapping[str, Store]] = {
    "/loki/api/v1/query_range": "logs",
    "/api/v1/query_range": "metrics",
}
PARAMS: Final[Mapping[Store, frozenset[str]]] = {
    "logs": frozenset({"query", "start", "end", "limit", "direction"}),
    "metrics": frozenset({"query", "start", "end", "step"}),
}
ULID: Final = "[0-7][0-9A-HJKMNP-TV-Z]{25}"
NODE: Final = "[a-z][a-z0-9]*"
HELD: Final[Mapping[Store, re.Pattern[str]]] = {
    "logs": re.compile(
        rf'\{{[^{{}}]*\}} \| potka_run_id="({ULID})" \| potka_node="{NODE}"(?: \| .*)?', re.DOTALL
    ),
    "metrics": re.compile(
        rf'[^{{}}]*\{{potka_run_id="({ULID})",potka_node="{NODE}"[,}}][^{{]*', re.DOTALL
    ),
}
"""A query that is held to a run, by store: the run is its first group."""
JSON: Final = {"content-type": "application/json"}


@dataclass(frozen=True)
class Query:
    """One query that was asked.

    Attributes:
        store: Which store it is for.
        method: The request's method.
        path: The request's path, without its parameters.
        params: The request's parameters, each once.
        headers: The request's headers, their names in lowercase.
    """

    store: Store
    method: str
    path: str
    params: Mapping[str, str]
    headers: Mapping[str, str]

    @property
    def text(self) -> str:
        """The query itself."""
        return self.params["query"]


def streams(entries: list[tuple[int, str]]) -> bytes:
    """Loki's answer to a range query of logs that found ENTRIES: a time in nanoseconds, a line."""
    values = [[str(at), line] for at, line in entries]
    result = [{"stream": {"service_name": "unknown_service"}, "values": values}] if values else []
    data = {"resultType": "streams", "result": result, "stats": {}}
    return json.dumps({"status": "success", "data": data}).encode()


def matrix(samples: list[tuple[float, str]]) -> bytes:
    """Prometheus' answer to a range query that found one series of SAMPLES: a time, a value."""
    values = [[at, value] for at, value in samples]
    result = [{"metric": {}, "values": values}] if values else []
    return json.dumps(
        {"status": "success", "data": {"resultType": "matrix", "result": result}}
    ).encode()


class FakeQueryProxy:
    """The query proxy's side of the two queries.

    Attributes:
        socket: Where it listens.
        entries: The log entries that were collected, by run: each a time
            in nanoseconds and a line.
        samples: The samples of the one series a query finds, by run:
            each a time in seconds and a value as the store writes it.
        faults: What is done instead of answering, by store.
        asked: Every query that arrived for a store, in order.
        refused: The method and the path of every request that is no
            query of the two.
        unfiltered: The queries that name no run.
        errors: What went wrong in it that no test asked for.
    """

    def __init__(self, directory: Path) -> None:
        """Listen in DIRECTORY once entered."""
        self.socket: Final = str(directory / "query.sock")
        self.entries: dict[str, list[tuple[int, str]]] = {}
        self.samples: dict[str, list[tuple[float, str]]] = {}
        self.faults: dict[Store, Fault] = {}
        self.asked: list[Query] = []
        self.refused: list[tuple[str, str]] = []
        self.unfiltered: list[Query] = []
        self.errors: list[Exception] = []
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
        await asyncio.wait_for(self._server.wait_closed(), 20)
        if self.errors:
            raise AssertionError(f"the query proxy of the tests broke: {self.errors!r}")

    def _connected(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.ensure_future(self._serve(reader, writer))
        self._serving.add(task)
        task.add_done_callback(self._serving.discard)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            request_line, *lines = head.decode("latin-1").split("\r\n")
            method, target, _ = request_line.split(" ")
            headers = {
                name.strip().lower(): value.strip()
                for name, _, value in (line.partition(":") for line in lines if line)
            }
            said = await self._route(method, target, headers, writer)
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
        self, method: str, target: str, headers: Mapping[str, str], writer: asyncio.StreamWriter
    ) -> bytes | None:
        split = urlsplit(target)
        store = PATHS.get(split.path)
        pairs = parse_qsl(split.query, keep_blank_values=True, strict_parsing=bool(split.query))
        params = dict(pairs)
        if method != "GET" or store is None:
            self.refused.append((method, split.path))
            return answer(403)
        query = Query(store, method, split.path, params, dict(headers))
        self.asked.append(query)
        fault = self.faults.get(store)
        if fault == "drop":
            return None
        if fault == "stall":
            writer.write(b"HTTP/1.1 200 OK\r\ncontent-length: 64\r\n\r\n")
            await writer.drain()
        if fault in ("silent", "stall"):
            await asyncio.Event().wait()
        if fault == "drip":
            writer.write(b"HTTP/1.1 200 OK\r\ncontent-length: 1000000\r\n\r\n")
            while True:
                writer.write(b" ")
                await writer.drain()
                await asyncio.sleep(DRIP_S)
        if fault == "half":
            return answer(200, streams([(1, "half")]), JSON)[:-9]
        if isinstance(fault, tuple):
            return answer(*fault)
        if isinstance(fault, bytes):
            return fault
        if len(pairs) != len(params) or set(params) != PARAMS[store]:
            # A parameter given twice, one that is missing, or one that no query has.
            return answer(400, b"bad parameters")
        return self._found(query)

    def _found(self, query: Query) -> bytes:
        """The answer to QUERY from what was collected of its run."""
        held = HELD[query.store].fullmatch(query.text)
        once = query.text.count("potka_run_id") == 1 and query.text.count("potka_node") == 1
        if held is None or not once:
            self.unfiltered.append(query)
            return answer(400, b"parse error")
        run = held[1]
        if query.store == "metrics":
            return answer(200, matrix(self.samples.get(run, [])), JSON)
        newest = query.params["direction"] == "backward"
        found = sorted(self.entries.get(run, []), key=lambda entry: entry[0], reverse=newest)
        return answer(200, streams(found[: int(query.params["limit"])]), JSON)
