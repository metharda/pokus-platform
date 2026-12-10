"""Searching what was collected of a run's nodes, for the two tools that query logs and metrics.

Neither tool has a command, and neither touches an instance: both ask the
host's read-only query proxy, on its Unix socket, and nothing else. A
model writes no query. It names a node, a service or a measure, a level
and how far back to look, each checked against the run's registration or
a closed list, and the query is written here:

1. **The run's filter comes first.** Every query holds the run's ID,
   which is the ID of the run the call's permit was admitted for and no
   argument's, and the node's alias, before anything an argument can
   say. A query without both is never sent.
2. **A value is a value.** Whatever stands in a query between quotes is
   held to an alphabet without a quote, a backslash, a brace or a space
   (`SAFE_RE`); the level and the measure are looked up in a closed
   list, and their own words never reach a query.
3. **The time** is ``since`` back from now, and no more than `MOST_S`: a
   run is far younger, and its filter shows nothing older than it.
4. **One request**, a GET, once. The answer must be whole within the
   time limit, no larger than `MAX_ANSWER`, and of the form the store
   gives a query of that kind. Any other answer is the failure
   ``telemetry_unavailable``, never a result: a model is not told that a
   node logged nothing when nobody was asked.

What a model is given is text. For logs: a line an entry, the newest
first, each with its time and its message, so that what is cut from a
long answer is the oldest. For metrics: a line a sample, the oldest
first, each with its time and its value. No label of an entry or a
sample is shown, and an answer without an entry is an empty text. Of
a text no more than `KEEP` bytes are kept, from its beginning. An
answer is read off the event loop.

Four things here are written from the stores' and the collector's own
descriptions and were not seen on a host. They are the constants of one
block below, each marked: where the proxy serves each store, how a
target's log entries are selected, which fields of an entry hold its
unit, its level and its message, and what the three measures are read
from.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import time
from collections.abc import Callable, Mapping
from concurrent.futures import Executor
from datetime import UTC, datetime
from functools import partial
from typing import Any, Final, Literal

import httpx
from potka_core.client import BASE_URL
from potka_tools.arguments import Call

from potka_executor.errors import Failure
from potka_executor.outputs import Stream
from potka_executor.pipeline import Ask, Done, NoPermit, Permit

LOGS: Final = "query_logs"
"""The handler's name, as the tool that searches logs gives it."""
METRICS: Final = "query_metrics"
"""The handler's name, as the tool that shows a measure gives it."""

RUN_LABEL: Final = "potka_run_id"
"""What holds a run's ID, on a log entry and on a sample."""
NODE_LABEL: Final = "potka_node"
"""What holds a node's alias, on a log entry and on a sample."""

# What was not seen on a host. Each is the store's or the collector's own word.
# TODO(verify): the path under which the query proxy serves Loki's range query.
LOGS_PATH: Final = "/loki/api/v1/query_range"
# TODO(verify): the path under which the query proxy serves Prometheus' range query.
METRICS_PATH: Final = "/api/v1/query_range"
# TODO(verify): a selector that holds every log entry of a target.
STREAMS: Final = '{service_name=~".+"}'
# TODO(verify): the fields of a target's log entry that hold its unit, its level and its
# message: the journal's own names, in an entry that is a JSON object.
UNIT_FIELD: Final = "_SYSTEMD_UNIT"
LEVEL_FIELD: Final = "PRIORITY"
TEXT_FIELD: Final = "MESSAGE"
# TODO(verify): the values of the level's field, as a pattern, for each least severe level.
LEVELS: Final[Mapping[str, str]] = {"error": "[0-3]", "warning": "[0-4]", "info": "[0-6]"}
# TODO(verify): the samples each measure is read from. A measure is what stands before
# the run's filter and what stands after it.
MEASURES: Final[Mapping[str, tuple[str, str]]] = {
    "cpu_usage": ("1 - avg(rate(system_cpu_time_seconds_total{", ',state="idle"}[2m]))'),
    "memory_usage": ("sum(system_memory_usage_bytes{", ',state="used"})'),
    "disk_usage": ("sum(system_filesystem_usage_bytes{", ',state="used",mountpoint="/"})'),
}

SAFE_RE: Final = re.compile(r"[A-Za-z0-9@._:-]+")
"""What a value between a query's quotes is made of: nothing that ends a
string, begins an escape or is read as a part of a query."""
SINCE_RE: Final = re.compile(r"([0-9]{1,4})(s|m|h|d)")
SECONDS: Final[Mapping[str, int]] = {"s": 1, "m": 60, "h": 3600, "d": 86400}
MOST_S: Final = 7 * 86400
"""The furthest back a query looks, in seconds."""
MOST_LINES: Final = 1000
"""The most log entries that are asked for."""
POINTS: Final = 60
"""About how many samples of a measure are asked for."""
LEAST_STEP_S: Final = 15
"""The least seconds between two samples that are asked for."""
MAX_ANSWER: Final = 8 * 1024 * 1024
"""The most bytes of an answer that are read."""
KEEP: Final = 262_144
"""The most bytes that are kept of the text an answer is shown as."""
NUMBER_RE: Final = re.compile(r"[+-]?(Inf|NaN|[0-9]+(\.[0-9]+)?(e[+-]?[0-9]+)?)")
"""A sample's value, as the store writes one."""
LAST_NS: Final = 2**63 - 1
"""The last moment a time can name, in nanoseconds."""
DIGITS: Final = len(str(LAST_NS))

Kind = Literal["streams", "matrix"]


def connected(path: str, timeout_s: float) -> httpx.AsyncClient:
    """A client of the query proxy's socket at PATH."""
    return httpx.AsyncClient(
        transport=httpx.AsyncHTTPTransport(uds=path, trust_env=False),
        base_url=BASE_URL,
        timeout=timeout_s,
        trust_env=False,
    )


def quoted(value: str) -> str:
    """VALUE between a query's quotes.

    Raises:
        ValueError: VALUE has a character that a value of a query has not.
    """
    if type(value) is not str or SAFE_RE.fullmatch(value) is None:
        raise ValueError("not a value of a query")
    return f'"{value}"'


def seconds(since: str) -> int:
    """How far back SINCE looks, in seconds: at least one, at most `MOST_S`.

    Raises:
        ValueError: SINCE is not a number and a unit of time.
    """
    said = SINCE_RE.fullmatch(since) if type(since) is str else None
    if said is None:
        raise ValueError("not a span of time")
    return max(1, min(int(said[1]) * SECONDS[said[2]], MOST_S))


def _own(run_id: str, node: str) -> tuple[str, str]:
    """The two parts of the run's filter: the run's, and the node's."""
    return f"{RUN_LABEL}={quoted(run_id)}", f"{NODE_LABEL}={quoted(node)}"


def logs_query(run_id: str, node: str, service: str, level: str) -> str:
    """The query for the entries of SERVICE on NODE in the run RUN_ID, of LEVEL or more severe.

    Raises:
        ValueError: A value is none of a query.
        KeyError: LEVEL is no level.
    """
    run, where = _own(run_id, node)
    return (
        f"{STREAMS} | {run} | {where}"
        f' | json unit="{UNIT_FIELD}", priority="{LEVEL_FIELD}"'
        f' | unit={quoted(service)} | priority=~"{LEVELS[level]}"'
    )


def metrics_query(run_id: str, node: str, metric: str) -> str:
    """The query for the measure METRIC of NODE in the run RUN_ID.

    Raises:
        ValueError: A value is none of a query.
        KeyError: METRIC is no measure.
    """
    before, after = MEASURES[metric]
    run, where = _own(run_id, node)
    return f"{before}{run},{where}{after}"


def _at(second: int, fraction: str = "") -> str:
    """The time SECOND seconds after 1970, in UTC, with FRACTION of a second after it."""
    return datetime.fromtimestamp(second, UTC).strftime("%Y-%m-%dT%H:%M:%S") + fraction + "Z"


def _message(line: str) -> str:
    """What an entry says: its message when it is an object with one, or the entry as it is."""
    if line.startswith("{"):
        try:
            entry = json.loads(line)
        except (ValueError, RecursionError):
            return line
        if isinstance(entry, dict) and isinstance(entry.get(TEXT_FIELD), str):
            return str(entry[TEXT_FIELD])
    return line


def logs_text(result: list[Any]) -> bytes | None:
    """The text of a log query's RESULT, the newest entry first; None when it is no such result."""
    entries: list[tuple[int, str]] = []
    for stream in result:
        values = stream.get("values") if isinstance(stream, dict) else None
        if not isinstance(values, list):
            return None
        for value in values:
            if not isinstance(value, list) or len(value) < 2:
                return None
            at, line = value[0], value[1]
            if not (
                isinstance(at, str) and at.isascii() and at.isdigit() and isinstance(line, str)
            ):
                return None
            if len(at) > DIGITS or int(at) > LAST_NS:
                # More digits than a time has are not read as a number at all.
                return None
            entries.append((int(at), line))
    # Sorted by time alone: entries of one moment stay in the order they came in.
    entries.sort(key=lambda entry: entry[0], reverse=True)
    lines = [f"{_at(at // 10**9, f'.{at % 10**9:09d}')} {_message(line)}\n" for at, line in entries]
    return "".join(lines).encode("utf-8", errors="replace")


def metrics_text(result: list[Any]) -> bytes | None:
    """The text of a measure's RESULT, the oldest sample first; None when it is no such result."""
    if len(result) > 1:
        # A measure is one series: more is the answer to another query.
        return None
    lines: list[str] = []
    for series in result:
        values = series.get("values") if isinstance(series, dict) else None
        if not isinstance(values, list):
            return None
        for value in values:
            if not isinstance(value, list) or len(value) != 2:
                return None
            at, number = value
            # Compared, and nothing else: no number is too large or too odd for that.
            timed = type(at) in (int, float) and 0 <= at <= LAST_NS // 10**9
            if not timed or not isinstance(number, str) or NUMBER_RE.fullmatch(number) is None:
                return None
            lines.append(f"{_at(int(at))} {number}\n")
    return "".join(lines).encode("ascii")


def _result(body: bytes, kind: Kind) -> list[Any] | None:
    """The result in BODY, when BODY is a store's answer of KIND to a query that succeeded."""
    try:
        said = json.loads(body)
    except (ValueError, RecursionError):
        return None
    data = said.get("data") if isinstance(said, dict) else None
    if not isinstance(data, dict) or said.get("status") != "success":
        return None
    result = data.get("result")
    if data.get("resultType") != kind or not isinstance(result, list):
        return None
    return result


def _text(body: bytes, kind: Kind) -> bytes | None:
    """The text BODY is shown as, when BODY is a store's answer of KIND; None when it is not."""
    result = _result(body, kind)
    if result is None:
        return None
    return logs_text(result) if kind == "streams" else metrics_text(result)


class Queries:
    """The asker of the query proxy, for the two tools that query."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        timeout_s: float,
        threads: Executor | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        """Ask through CLIENT.

        Args:
            client: A client of the query proxy's socket.
            timeout_s: The seconds the proxy has for a whole answer.
            threads: The threads an answer is read in: the event loop's
                own without them.
            clock: The time of day, in seconds since 1970.

        Raises:
            ValueError: The time limit is no time.
        """
        if type(timeout_s) not in (int, float) or not 0 < timeout_s < math.inf:
            raise ValueError("not the seconds of a time limit")
        self._client: Final = client
        self._timeout_s: Final = timeout_s
        self._threads: Final = threads
        self._clock: Final = clock

    async def logs(self, permit: Permit, call: Call, ask: Ask) -> Done:
        """The log entries of the service CALL names, on its node, in the permit's run.

        Raises:
            NoPermit: The permit's work was not started, CALL is not the
                permit's, or its tool is not one that searches logs.
                Nothing is asked.
            Failure: ``telemetry_unavailable``: no answer to the query
                that is a store's answer to it.
        """
        node = self._node(permit, call, LOGS)
        # As the call holds them: what is no text is no value of a query.
        said: Mapping[str, Any] = call.args
        query, span = None, 0
        try:
            run_id = permit.admitted.run.run_id
            query = logs_query(run_id, node, said["service"], said["level"])
            span = seconds(said["since"])
        except (ValueError, KeyError, TypeError):
            query = None
        if query is None:
            # Never: the call was checked against the run's registration and the tool's lists.
            raise NoPermit("not_allowed")
        end = int(self._clock())
        params = {
            "query": query,
            "start": str((end - span) * 10**9),
            "end": str(end * 10**9),
            "limit": str(MOST_LINES),
            "direction": "backward",
        }
        text = await self._answered(LOGS_PATH, params, "streams")
        if text is None:
            raise Failure("telemetry_unavailable")
        return Done(status="ok", stdout=Stream(text[:KEEP], len(text)))

    async def metrics(self, permit: Permit, call: Call, ask: Ask) -> Done:
        """The samples of the measure CALL names, of its node, in the permit's run.

        Raises:
            NoPermit: The permit's work was not started, CALL is not the
                permit's, or its tool is not one that shows a measure.
                Nothing is asked.
            Failure: ``telemetry_unavailable``: no answer to the query
                that is a store's answer to it.
        """
        node = self._node(permit, call, METRICS)
        # As the call holds them: what is no text is no value of a query.
        said: Mapping[str, Any] = call.args
        query, span = None, 0
        try:
            query = metrics_query(permit.admitted.run.run_id, node, said["metric"])
            span = seconds(said["since"])
        except (ValueError, KeyError, TypeError):
            query = None
        if query is None:
            # Never: the call was checked against the run's registration and the tool's lists.
            raise NoPermit("not_allowed")
        end = int(self._clock())
        params = {
            "query": query,
            "start": str(end - span),
            "end": str(end),
            "step": str(max(LEAST_STEP_S, span // POINTS)),
        }
        text = await self._answered(METRICS_PATH, params, "matrix")
        if text is None:
            raise Failure("telemetry_unavailable")
        return Done(status="ok", stdout=Stream(text[:KEEP], len(text)))

    @staticmethod
    def _node(permit: Permit, call: Call, handler: str) -> str:
        """The node CALL names, for a call that is the used permit's own and HANDLER's.

        Raises:
            NoPermit: It is not.
        """
        node = call.node
        own = permit.used and call == permit.call and call.tool.handler == handler
        if not own or node is None or permit.admitted.run.context.node(node) is None:
            # Never: the pipeline starts a call's own handler, for a node of its run.
            raise NoPermit("not_allowed")
        return node

    async def _answered(self, path: str, params: dict[str, str], kind: Kind) -> bytes | None:
        """One GET of PATH, once: the text of a whole answer of KIND, or None.

        The answer must be whole within the time limit and no larger
        than `MAX_ANSWER`. A redirect is not followed, and an answer in
        another encoding than its own is not read. What was taken is
        read in a thread: an answer can be large.
        """
        headers = {"accept": "application/json", "accept-encoding": "identity"}
        try:
            async with (
                asyncio.timeout(self._timeout_s),
                self._client.stream(
                    "GET",
                    path,
                    params=params,
                    headers=headers,
                    timeout=self._timeout_s,
                    follow_redirects=False,
                ) as response,
            ):
                if response.status_code != httpx.codes.OK or "content-encoding" in response.headers:
                    return None
                taken = bytearray()
                async for block in response.aiter_raw():
                    taken += block
                    if len(taken) > MAX_ANSWER:
                        return None
        except (httpx.HTTPError, httpx.InvalidURL, httpx.StreamError, TimeoutError, OSError):
            return None
        read = partial(_text, bytes(taken), kind)
        return await asyncio.get_running_loop().run_in_executor(self._threads, read)
