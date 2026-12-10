"""The two tools that query what was collected: a query is written here, its run's filter first."""

from __future__ import annotations

import asyncio
import json
import re
import threading
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from potka_core.client import BASE_URL
from potka_executor import queries as module
from potka_executor.bundle import bundle_hash
from potka_executor.errors import Failure
from potka_executor.handlers import APART
from potka_executor.outputs import Stream
from potka_executor.pipeline import Ask, Done, Handler, Helper, NoPermit, Permit, Recorded
from potka_executor.policy import Decision
from potka_executor.queries import (
    KEEP,
    LEAST_STEP_S,
    LEVELS,
    LOGS,
    LOGS_PATH,
    MAX_ANSWER,
    MEASURES,
    METRICS,
    METRICS_PATH,
    MOST_LINES,
    MOST_S,
    NODE_LABEL,
    POINTS,
    RUN_LABEL,
    STREAMS,
    Queries,
    connected,
    logs_query,
    logs_text,
    metrics_query,
    metrics_text,
    quoted,
    seconds,
)
from potka_executor.sessions import Sessions
from potka_testing.contract import Database
from potka_testing.executor import NO_PROXY, Targets, carried, targets
from potka_testing.opa import BUNDLE
from potka_testing.orchestrator import answer
from potka_testing.pipelines import Rig, rig, unasked
from potka_testing.query_proxy import JSON, FakeQueryProxy, Fault, matrix, streams
from potka_testing.registrations import (
    INSTANCES,
    OTHER_RUN,
    PROBE_CLIENT,
    REGISTRY,
    RUN,
    TOKEN,
    registered,
)
from potka_tools.arguments import Call, check
from potka_tools.registry import Tool

pytestmark = pytest.mark.anyio
RELEASE = bundle_hash(BUNDLE)
OFFERED = ("list_nodes", "get_service_status", "query_logs", "query_metrics")
NOW = 1_800_000_000
"""The time of day of the tests, in seconds."""
NS = 10**9
THEN = "2027-01-15T08:00:00"
"""`NOW` as it is shown."""
OWN = f'potka_run_id="{RUN}" | potka_node="web"'
NGINX = (
    '{service_name=~".+"} | ' + OWN + ' | json unit="_SYSTEMD_UNIT", priority="PRIORITY"'
    ' | unit="nginx.service" | priority=~"[0-4]"'
)
"""The query for the warnings of nginx on the web node of the tests' run."""
FILTER = f'potka_run_id="{RUN}",potka_node="web"'
CPU = "1 - avg(rate(system_cpu_time_seconds_total{" + FILTER + ',state="idle"}[2m]))'
SERVICES = {"web": ("nginx.service", "webapp.service"), "db": ("postgresql.service",)}
LOGS_ARGS = {"node": "web", "service": "nginx.service"}
CPU_ARGS = {"node": "web", "metric": "cpu_usage"}
ARGS = {"query_logs": LOGS_ARGS, "query_metrics": CPU_ARGS}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def lab() -> Iterator[Targets]:
    with targets() as made:
        yield made


@pytest.fixture
async def proxy(tmp_path: Path) -> AsyncIterator[FakeQueryProxy]:
    async with FakeQueryProxy(tmp_path) as fake:
        yield fake


@pytest.fixture
async def asks(proxy: FakeQueryProxy) -> AsyncIterator[Queries]:
    async with connected(proxy.socket, 1) as client:
        yield Queries(client, timeout_s=1, clock=lambda: NOW + 0.9)


@pytest.fixture
async def made(
    migrated_database: Database, opa_server: str, lab: Targets, asks: Queries
) -> AsyncIterator[Rig]:
    offered = rig(
        migrated_database,
        opa_server,
        handlers=carried(lab.client, queries=asks),
        commands=lab.runner(),
        tools=list(OFFERED),
        evidence_tools=["list_nodes"],
    )
    async with offered as ready:
        yield ready


def of(name: str) -> Tool:
    found = REGISTRY.tool(name)
    assert found is not None
    return found


async def fails(word: str, call: Any) -> None:
    with pytest.raises(Failure) as raised:
        await asyncio.wait_for(call, 20)
    assert (raised.value.failure, raised.value.status) == (word, 503)
    assert raised.value.__cause__ is None and raised.value.__context__ is None


def failures(made: Rig) -> list[str]:
    return [str(e.data["failure"]) for e in made.fake.taken if e.type == "potka.exec.failure"]


def nothing_ran(lab: Targets) -> bool:
    return all(lab.ran(name) == [] for name in (*INSTANCES.values(), PROBE_CLIENT))


def entry(message: str, unit: str = "nginx.service", priority: str = "3") -> str:
    """A journal's entry as a target's collector sends it."""
    return json.dumps({"MESSAGE": message, "PRIORITY": priority, "_SYSTEMD_UNIT": unit})


def at(before: int) -> str:
    """The time BEFORE seconds before `NOW`, as an entry's is shown."""
    return datetime.fromtimestamp(NOW - before, UTC).strftime("%Y-%m-%dT%H:%M:%S.000000000Z")


def repr_short(value: Any) -> str:
    """A parameter's name: its beginning, since a test's name is in its environment."""
    return repr(value)[:60]


def skeleton(query: str) -> str:
    """QUERY with nothing between each pair of quotes."""
    return re.sub(r'"[^"\\]*"', '""', query)


# What is written from descriptions, in one place.


def test_what_was_not_seen_on_a_host_is_the_stores_own_words() -> None:
    assert (LOGS, METRICS) == ("query_logs", "query_metrics")
    assert (of(LOGS).handler, of(METRICS).handler) == (LOGS, METRICS)
    assert (LOGS_PATH, METRICS_PATH) == ("/loki/api/v1/query_range", "/api/v1/query_range")
    assert (RUN_LABEL, NODE_LABEL, STREAMS) == (
        "potka_run_id",
        "potka_node",
        '{service_name=~".+"}',
    )
    assert (module.UNIT_FIELD, module.LEVEL_FIELD, module.TEXT_FIELD) == (
        "_SYSTEMD_UNIT",
        "PRIORITY",
        "MESSAGE",
    )
    assert dict(LEVELS) == {"error": "[0-3]", "warning": "[0-4]", "info": "[0-6]"}
    assert dict(MEASURES) == {
        "cpu_usage": ("1 - avg(rate(system_cpu_time_seconds_total{", ',state="idle"}[2m]))'),
        "memory_usage": ("sum(system_memory_usage_bytes{", ',state="used"})'),
        "disk_usage": ("sum(system_filesystem_usage_bytes{", ',state="used",mountpoint="/"})'),
    }
    # The levels and the measures are the registry's own lists, each one and no other.
    assert set(LEVELS) == set(of(LOGS).args["level"].enum or ())
    assert set(MEASURES) == set(of(METRICS).args["metric"].enum or ())
    assert (MOST_S, MOST_LINES, POINTS, LEAST_STEP_S, MAX_ANSWER) == (
        604_800,
        1000,
        60,
        15,
        8_388_608,
    )
    # Neither tool changes anything, and neither touches an instance.
    assert not of(LOGS).mutating and not of(METRICS).mutating
    assert {"list_nodes", LOGS, METRICS} == APART


# The parts of a query.


@pytest.mark.parametrize(
    "value", ["web", "nginx.service", "getty@tty1.service", "a_b-c.d:e", RUN, "0", "A"]
)
def test_a_value_of_a_query_stands_between_quotes_as_it_is(value: str) -> None:
    assert quoted(value) == f'"{value}"'


@pytest.mark.parametrize(
    "value",
    [
        "",
        'a"b',
        "a\\b",
        "a b",
        "a\nb",
        "a\tb",
        "a{b",
        "a}b",
        "a|b",
        "a=b",
        "a~b",
        "a,b",
        "a`b",
        "a'b",
        "a/b",
        "a*b",
        "a[b]",
        "a(b)",
        "a$b",
        "a#b",
        "größe",
        "a\x00b",
        "web\n",
        7,
        None,
        b"web",
    ],
)
def test_what_could_end_a_string_or_be_read_as_a_query_is_no_value(value: Any) -> None:
    with pytest.raises(ValueError, match=r"^not a value of a query$"):
        quoted(value)


@pytest.mark.parametrize(
    ("since", "span"),
    [
        ("1s", 1),
        ("0s", 1),
        ("0000d", 1),
        ("90s", 90),
        ("15m", 900),
        ("1h", 3600),
        ("36h", 129_600),
        ("2d", 172_800),
        ("7d", 604_800),
        ("8d", 604_800),
        ("169h", 604_800),
        ("9999d", 604_800),
        ("9999s", 9999),
    ],
)
def test_a_span_is_a_number_and_a_unit_at_least_a_second_and_at_most_a_week(
    since: str, span: int
) -> None:
    assert seconds(since) == span


@pytest.mark.parametrize(
    "since",
    ["", "1", "s", "1w", "1H", "10000s", " 1s", "1s ", "1s\n", "-1s", "1.5h", "\u0661h", 5, None],
)
def test_what_is_no_number_and_unit_is_no_span(since: Any) -> None:
    with pytest.raises(ValueError, match=r"^not a span of time$"):
        seconds(since)


def test_the_query_of_logs_holds_the_run_and_the_node_before_anything_else() -> None:
    assert logs_query(RUN, "web", "nginx.service", "warning") == NGINX
    assert logs_query(RUN, "db", "postgresql.service", "error") == (
        '{service_name=~".+"} | potka_run_id="' + RUN + '" | potka_node="db"'
        ' | json unit="_SYSTEMD_UNIT", priority="PRIORITY"'
        ' | unit="postgresql.service" | priority=~"[0-3]"'
    )
    assert logs_query(RUN, "web", "nginx.service", "info").endswith('| priority=~"[0-6]"')
    # A level is looked up, and its own word is in no query.
    for level in LEVELS:
        assert level not in logs_query(RUN, "web", "nginx.service", level)
    with pytest.raises(KeyError):
        logs_query(RUN, "web", "nginx.service", "debug")
    with pytest.raises(KeyError):
        logs_query(RUN, "web", "nginx.service", '[0-7]" or "')
    for run, node, service in (
        (RUN + '"', "web", "nginx.service"),
        (RUN, 'web" | potka_node=~".+', "nginx.service"),
        (RUN, "web", 'nginx.service" or unit=~".+'),
        (RUN, "web", "nginx.service\\"),
        ("", "web", "nginx.service"),
    ):
        with pytest.raises(ValueError, match=r"^not a value of a query$"):
            logs_query(run, node, service, "warning")


def test_the_query_of_a_measure_holds_the_run_and_the_node_first_among_what_it_selects() -> None:
    assert metrics_query(RUN, "web", "cpu_usage") == CPU
    assert metrics_query(RUN, "db", "memory_usage") == (
        'sum(system_memory_usage_bytes{potka_run_id="' + RUN + '",potka_node="db",state="used"})'
    )
    assert metrics_query(RUN, "web", "disk_usage") == (
        "sum(system_filesystem_usage_bytes{" + FILTER + ',state="used",mountpoint="/"})'
    )
    for metric in ("up", "cpu_usage}", "", 'cpu_usage{potka_run_id=~".+"}'):
        with pytest.raises(KeyError):
            metrics_query(RUN, "web", metric)
    for run, node in ((RUN + '"', "web"), (RUN, 'web"} or up{a="'), (RUN, "")):
        with pytest.raises(ValueError, match=r"^not a value of a query$"):
            metrics_query(run, node, "cpu_usage")
    # Every measure is one selector, which the filter stands in.
    for before, after in MEASURES.values():
        assert before.endswith("{") and after.startswith(",") and before.count("{") == 1
        assert (before + after).count("}") == 1


# What a run names, and whatever else the alphabet of a query's values passes.
VALUES = st.from_regex(r"[A-Za-z0-9@._:-]{1,255}", fullmatch=True)
ALIASES = st.from_regex(r"[a-z][a-z0-9]{0,14}", fullmatch=True) | VALUES
UNITS = st.from_regex(r"[a-z0-9@._-]{1,250}\.service", fullmatch=True) | VALUES
RUNS = st.from_regex(r"[0-7][0-9A-HJKMNP-TV-Z]{25}", fullmatch=True) | VALUES


@settings(max_examples=400, deadline=None)
@given(run=RUNS, node=ALIASES, service=UNITS, level=st.sampled_from(sorted(LEVELS)))
def test_whatever_a_run_names_its_query_of_logs_has_one_form_and_the_run_s_filter(
    run: str, node: str, service: str, level: str
) -> None:
    query = logs_query(run, node, service, level)
    assert query.startswith(f'{STREAMS} | potka_run_id="{run}" | potka_node="{node}" | json ')
    assert query.count("potka_run_id") == 1 and query.count("potka_node") == 1
    # What a run names stands between quotes and nowhere else: the query's own words are
    # the same for every run, node and service.
    assert skeleton(query) == skeleton(NGINX)
    assert re.findall(r'"([^"]*)"', query)[1:3] == [run, node]
    assert re.findall(r'"([^"]*)"', query)[5] == service


@settings(max_examples=400, deadline=None)
@given(run=RUNS, node=ALIASES, metric=st.sampled_from(sorted(MEASURES)))
def test_whatever_a_run_names_its_query_of_a_measure_has_one_form_and_the_run_s_filter(
    run: str, node: str, metric: str
) -> None:
    query = metrics_query(run, node, metric)
    before, after = MEASURES[metric]
    assert query == f'{before}potka_run_id="{run}",potka_node="{node}"{after}'
    assert query.count("potka_run_id") == 1 and query.count("potka_node") == 1
    assert skeleton(query) == skeleton(metrics_query(RUN, "web", metric))


# What a model is shown.


def test_the_entries_of_every_stream_are_shown_newest_first_each_with_its_time_and_message() -> (
    None
):
    result = [
        {"stream": {"a": "1"}, "values": [[str(NOW * NS + 5), entry("third")], ["1", "first"]]},
        {"stream": {"a": "2"}, "values": [[str(NOW * NS), "second", {"more": "x"}]]},
        {"stream": {}, "values": []},
    ]
    assert (
        logs_text(result)
        == (
            f"{THEN}.000000005Z third\n{THEN}.000000000Z second\n"
            "1970-01-01T00:00:00.000000001Z first\n"
        ).encode()
    )
    assert logs_text([]) == b""
    # Entries of one moment stay in the order they came in.
    same = [{"values": [["7", "a"], ["7", "b"], ["8", "c"], ["7", "d"]]}]
    assert [line[-2:-1] for line in (logs_text(same) or b"").splitlines(keepends=True)] == [
        b"c",
        b"a",
        b"b",
        b"d",
    ]
    # The last moment a time can name, and one past it.
    assert logs_text([{"values": [[str(2**63 - 1), "x"]]}]) == (
        b"2262-04-11T23:47:16.854775807Z x\n"
    )
    assert logs_text([{"values": [[str(2**63), "x"]]}]) is None


@pytest.mark.parametrize(
    ("line", "shown"),
    [
        (entry("upstream timed out"), "upstream timed out"),
        (entry("größe: 3 µs"), "größe: 3 µs"),
        (entry(""), ""),
        ('{"MESSAGE": "two\\nlines"}', "two\nlines"),
        # An entry that is no object with a message is shown as it is.
        ("plain text", "plain text"),
        ('{"MESSAGE": 5}', '{"MESSAGE": 5}'),
        ('{"MESSAGE": ["a"]}', '{"MESSAGE": ["a"]}'),
        ('{"message": "small letters"}', '{"message": "small letters"}'),
        ("{not json", "{not json"),
        ('["MESSAGE", "a list"]', '["MESSAGE", "a list"]'),
        ('"MESSAGE"', '"MESSAGE"'),
        ("{" * 100_000, "{" * 100_000),
        ('{"a": ' + "[" * 100_000, '{"a": ' + "[" * 100_000),
        ("", ""),
    ],
)
def test_an_entry_says_its_message_or_is_shown_as_it_is(line: str, shown: str) -> None:
    assert logs_text([{"values": [["0", line]]}]) == (
        f"1970-01-01T00:00:00.000000000Z {shown}\n".encode()
    )


def test_a_character_that_has_no_bytes_is_shown_as_a_mark() -> None:
    assert logs_text([{"values": [["0", "a\ud800b"]]}]) == b"1970-01-01T00:00:00.000000000Z a?b\n"


@pytest.mark.parametrize(
    "result",
    [
        ["a stream"],
        [None],
        [{}],
        [{"values": None}],
        [{"values": {"0": "x"}}],
        [{"values": ["0 x"]}],
        [{"values": [["0"]]}],
        [{"values": [[]]}],
        [{"values": [[0, "x"]]}],
        [{"values": [["0", 5]]}],
        [{"values": [["0", None]]}],
        [{"values": [["-1", "x"]]}],
        [{"values": [["1.5", "x"]]}],
        [{"values": [["", "x"]]}],
        [{"values": [["\u0661", "x"]]}],
        [{"values": [["0", "good"]]}, {"values": [["soon", "x"]]}],
        # More digits than a time has, and more than a number is read from.
        [{"values": [["1" + "0" * 19, "x"]]}],
        [{"values": [["1" * 5000, "x"]]}],
    ],
    ids=repr_short,
)
def test_a_result_that_is_none_of_logs_is_no_text(result: list[Any]) -> None:
    assert logs_text(result) is None


def test_the_samples_of_a_measure_are_shown_oldest_first_each_with_its_time_and_value() -> None:
    values = [[NOW, "0.25"], [NOW + 60.5, "1"], [NOW + 120, "NaN"], [0, "+Inf"], [1, "-1.5e-07"]]
    assert (
        metrics_text([{"metric": {}, "values": values}])
        == (
            f"{THEN}Z 0.25\n2027-01-15T08:01:00Z 1\n2027-01-15T08:02:00Z NaN\n"
            "1970-01-01T00:00:00Z +Inf\n1970-01-01T00:00:01Z -1.5e-07\n"
        ).encode()
    )
    assert metrics_text([]) == b"" and metrics_text([{"values": []}]) == b""
    assert metrics_text([{"values": [[2**63 // NS, "1"]]}]) == b"2262-04-11T23:47:16Z 1\n"


@pytest.mark.parametrize(
    "result",
    [
        # A measure is one series.
        [{"values": [[0, "1"]]}, {"values": [[0, "2"]]}],
        ["a series"],
        [{}],
        [{"values": None}],
        [{"values": [[0]]}],
        [{"values": [[0, "1", "more"]]}],
        [{"values": ["0 1"]}],
        [{"values": [["0", "1"]]}],
        [{"values": [[True, "1"]]}],
        [{"values": [[None, "1"]]}],
        [{"values": [[-1, "1"]]}],
        [{"values": [[float("inf"), "1"]]}],
        [{"values": [[float("nan"), "1"]]}],
        [{"values": [[2**63 // NS + 1, "1"]]}],
        [{"values": [[0, 1]]}],
        [{"values": [[0, None]]}],
        [{"values": [[0, ""]]}],
        [{"values": [[0, "1 2"]]}],
        [{"values": [[0, "1\n"]]}],
        [{"values": [[0, "0x1f"]]}],
        [{"values": [[0, "one"]]}],
        [{"values": [[0, "\u0661"]]}],
        [{"values": [[0, "1"], [1, "x"]]}],
        # A whole number that no fraction can hold.
        [{"values": [[10**400, "1"]]}],
        [{"values": [[-(10**400), "1"]]}],
    ],
    ids=repr_short,
)
def test_a_result_that_is_none_of_one_measure_is_no_text(result: list[Any]) -> None:
    assert metrics_text(result) is None


# The tools, through the pipeline and the query proxy's socket.


async def test_a_service_s_entries_are_asked_of_the_proxy_for_the_call_s_run_and_recorded(
    made: Rig, lab: Targets, proxy: FakeQueryProxy
) -> None:
    proxy.entries[RUN] = [
        (NOW * NS - 60 * NS, entry("worker process started", priority="6")),
        (NOW * NS - 5 * NS, entry("upstream timed out")),
        (NOW * NS - 30 * NS, "a line that is no object"),
    ]
    proxy.entries[OTHER_RUN] = [(NOW * NS - 1, entry("of another run"))]
    result = await made.agent("query_logs", LOGS_ARGS)
    assert (result.status, result.error, result.exit_code) == ("ok", None, None)
    assert (result.stderr, result.truncated) == ("", False)
    assert result.stdout == (
        "2027-01-15T07:59:55.000000000Z upstream timed out\n"
        "2027-01-15T07:59:30.000000000Z a line that is no object\n"
        "2027-01-15T07:59:00.000000000Z worker process started\n"
    )
    assert "another run" not in result.stdout
    # One query, a GET, with the defaults of the tool's arguments: an hour back from now,
    # warnings and worse.
    (asked,) = proxy.asked
    assert (asked.method, asked.path) == ("GET", "/loki/api/v1/query_range")
    assert dict(asked.params) == {
        "query": NGINX,
        "start": str((NOW - 3600) * NS),
        "end": str(NOW * NS),
        "limit": "1000",
        "direction": "backward",
    }
    assert asked.headers["accept-encoding"] == "identity"
    assert (proxy.refused, proxy.unfiltered) == ([], [])
    # The work has its row, which names the node and no instance, and nothing ran in a target.
    (call,) = made.rows("tool_calls")
    (work,) = made.rows("executions")
    assert work["tool_call_id"] == call["id"]
    assert (work["argv"], work["status"], work["exit_code"]) == ([], "ok", None)
    assert (work["node_alias"], work["instance_name"], work["truncated"]) == ("web", "", False)
    assert made.fake.artifacts[work["stdout_artifact"]] == result.stdout.encode()
    assert nothing_ran(lab)
    # A tool that reads: it is no execution of a tool that changes its target.
    assert made.run.mutating_calls == 0 and made.run.unusable is False


async def test_a_measure_s_samples_are_asked_of_the_proxy_for_the_call_s_run_and_recorded(
    made: Rig, lab: Targets, proxy: FakeQueryProxy
) -> None:
    proxy.samples[RUN] = [(NOW - 120, "0.25"), (NOW - 60, "0.5"), (NOW, "0.875")]
    proxy.samples[OTHER_RUN] = [(NOW, "99")]
    result = await made.agent("query_metrics", CPU_ARGS)
    assert (result.status, result.stderr, result.truncated) == ("ok", "", False)
    assert result.stdout == (
        "2027-01-15T07:58:00Z 0.25\n2027-01-15T07:59:00Z 0.5\n2027-01-15T08:00:00Z 0.875\n"
    )
    (asked,) = proxy.asked
    assert (asked.method, asked.path) == ("GET", "/api/v1/query_range")
    assert dict(asked.params) == {
        "query": CPU,
        "start": str(NOW - 3600),
        "end": str(NOW),
        "step": "60",
    }
    assert asked.headers["accept-encoding"] == "identity" and proxy.unfiltered == []
    (work,) = made.rows("executions")
    assert (work["argv"], work["status"], work["node_alias"], work["instance_name"]) == (
        [],
        "ok",
        "web",
        "",
    )
    assert made.fake.artifacts[work["stdout_artifact"]] == result.stdout.encode()
    assert nothing_ran(lab) and made.run.mutating_calls == 0


@pytest.mark.parametrize(
    ("since", "span", "step"),
    [
        ("1s", 1, 15),
        ("0s", 1, 15),
        ("15m", 900, 15),
        ("20m", 1200, 20),
        ("2d", 172_800, 2880),
        ("7d", 604_800, 10_080),
        ("9999d", 604_800, 10_080),
    ],
)
async def test_a_query_looks_back_as_far_as_was_asked_and_no_further_than_a_week(
    made: Rig, proxy: FakeQueryProxy, since: str, span: int, step: int
) -> None:
    assert (await made.agent("query_logs", {**LOGS_ARGS, "since": since})).status == "ok"
    assert (await made.agent("query_metrics", {**CPU_ARGS, "since": since})).status == "ok"
    logs, metrics = proxy.asked
    assert (logs.params["start"], logs.params["end"]) == (str((NOW - span) * NS), str(NOW * NS))
    assert (metrics.params["start"], metrics.params["end"]) == (str(NOW - span), str(NOW))
    assert metrics.params["step"] == str(step)
    # A span is no part of a query's text.
    assert (logs.text, metrics.text) == (NGINX, CPU)


async def test_a_node_that_logged_nothing_and_a_measure_without_a_sample_are_an_empty_answer(
    made: Rig, proxy: FakeQueryProxy
) -> None:
    proxy.entries[OTHER_RUN] = [(NOW * NS, "of another run")]
    proxy.samples[OTHER_RUN] = [(NOW, "1")]
    for tool, args in ARGS.items():
        result = await made.agent(tool, args)
        assert (result.status, result.stdout, result.truncated) == ("ok", "", False)
    assert len(proxy.asked) == 2 and made.run.unusable is False


async def test_of_a_long_answer_the_oldest_entries_are_what_is_cut(
    made: Rig, proxy: FakeQueryProxy
) -> None:
    proxy.entries[RUN] = [
        (NOW * NS - n * NS, entry(f"entry {n:04} " + "x" * 80)) for n in range(2000)
    ]
    result = await made.agent("query_logs", LOGS_ARGS)
    assert (result.status, result.truncated) == ("ok", True)
    lines = result.stdout.splitlines()
    # No more entries are asked for than the most, the newest of them.
    assert lines[0] == f"{THEN}.000000000Z entry 0000 " + "x" * 80
    shown = 65536 // len(lines[0] + "\n")
    assert [line[31:41] for line in lines[:shown]] == [f"entry {n:04}" for n in range(shown)]
    assert lines[-1] == f"[truncated {1000 * 123 - 65536} bytes]"
    # All that was answered is kept, the thousand entries.
    (work,) = made.rows("executions")
    kept = made.fake.artifacts[work["stdout_artifact"]]
    assert (work["truncated"], len(kept), kept.count(b"\n")) == (True, 123_000, 1000)


@pytest.mark.parametrize(("line", "kept_bytes"), [(262, 262_000), (263, KEEP), (5000, KEEP)])
async def test_no_more_of_an_answer_s_text_is_kept_than_its_bound_from_the_newest_entry_on(
    made: Rig, proxy: FakeQueryProxy, asks: Queries, line: int, kept_bytes: int
) -> None:
    assert KEEP == 262_144
    # A thousand entries, each LINE bytes as it is shown: its time, a space, its text, a line end.
    proxy.entries[RUN] = [(NOW * NS - n * NS, f"{n:04} " + "x" * (line - 37)) for n in range(1000)]
    with made.sessions.call("agent", TOKEN, "call-900") as admitted:
        permit = permit_for(admitted, checked(admitted, "query_logs", LOGS_ARGS))
        permit.use()
        done = await asks.logs(permit, permit.call, unasked)
    whole = "".join(f"{at(n)} {n:04} " + "x" * (line - 37) + "\n" for n in range(1000)).encode()
    assert len(whole) == 1000 * line
    assert (done.stdout.kept, done.stdout.size) == (whole[:kept_bytes], len(whole))
    assert done.stdout.cut is (kept_bytes < len(whole))
    # Through the pipeline the cut is the result's and the row's, and the artifact is what was kept.
    result = await made.agent("query_logs", LOGS_ARGS)
    work = made.rows("executions")[-1]
    assert made.fake.artifacts[work["stdout_artifact"]] == whole[:kept_bytes]
    assert (result.truncated, work["truncated"]) == (True, True)
    assert result.stdout.startswith(whole[:65536].decode())


async def test_no_more_of_a_measure_s_text_is_kept_than_its_bound_from_the_oldest_sample_on(
    made: Rig, proxy: FakeQueryProxy, asks: Queries
) -> None:
    # More samples than a store gives for a step: each a line of 25 bytes.
    proxy.samples[RUN] = [(n, "0.5") for n in range(20_000)]
    with made.sessions.call("agent", TOKEN, "call-900") as admitted:
        permit = permit_for(admitted, checked(admitted, "query_metrics", CPU_ARGS))
        permit.use()
        done = await asks.metrics(permit, permit.call, unasked)
    assert (len(done.stdout.kept), done.stdout.size, done.stdout.cut) == (KEEP, 500_000, True)
    assert done.stdout.kept.startswith(b"1970-01-01T00:00:00Z 0.5\n1970-01-01T00:00:01Z 0.5\n")


async def test_every_query_of_every_node_service_level_and_measure_holds_its_run_s_filter(
    made: Rig, proxy: FakeQueryProxy
) -> None:
    spans = ["1s", "15m", "1h", "36h", "9999d", "0s"]
    expected: list[tuple[str, str]] = []
    for node, services in SERVICES.items():
        for service in services:
            for level in sorted(LEVELS):
                since = spans[len(expected) % len(spans)]
                args = {"node": node, "service": service, "level": level, "since": since}
                assert (await made.agent("query_logs", args)).status == "ok"
                expected.append(("logs", logs_query(RUN, node, service, level)))
        for metric in sorted(MEASURES):
            since = spans[len(expected) % len(spans)]
            args = {"node": node, "metric": metric, "since": since}
            assert (await made.agent("query_metrics", args)).status == "ok"
            expected.append(("metrics", metrics_query(RUN, node, metric)))
    assert len(expected) == 15
    assert [(asked.store, asked.text) for asked in proxy.asked] == expected
    for asked in proxy.asked:
        # The run's ID once, the call's run's, before anything a call's argument says.
        assert re.findall(r'potka_run_id="([^"]*)"', asked.text) == [RUN]
        named = re.findall(r'potka_node="([^"]*)"', asked.text)
        assert len(named) == 1 and named[0] in SERVICES
        first = asked.text.index("potka_run_id")
        assert all(asked.text.find(said, 0, first) == -1 for said in (*SERVICES["web"], "db"))
    assert (proxy.unfiltered, proxy.refused) == ([], [])


# A call the checks do not pass asks nothing.


@pytest.mark.parametrize(
    ("tool", "args", "code"),
    [
        ("query_logs", {"node": "cache", "service": "nginx.service"}, "unknown_node"),
        ("query_logs", {"node": "web", "service": "postgresql.service"}, "not_in_context"),
        ("query_logs", {"node": "web", "service": 'nginx.service" or unit=~".+'}, None),
        ("query_logs", {**LOGS_ARGS, "level": "debug"}, None),
        ("query_logs", {**LOGS_ARGS, "level": '[0-7]"'}, None),
        ("query_logs", {**LOGS_ARGS, "since": "1w"}, None),
        ("query_logs", {**LOGS_ARGS, "since": "1h or 1"}, None),
        ("query_logs", {**LOGS_ARGS, "query": '{job=~".+"}'}, None),
        ("query_logs", {**LOGS_ARGS, "run_id": OTHER_RUN}, None),
        ("query_metrics", {"node": "web", "metric": "up"}, None),
        ("query_metrics", {"node": "web", "metric": 'up{potka_run_id=~".+"}'}, None),
        ("query_metrics", {"node": 'web"}', "metric": "cpu_usage"}, None),
        ("query_metrics", {**CPU_ARGS, "query": "up"}, None),
        ("query_metrics", {**CPU_ARGS, "step": "1"}, None),
    ],
)
async def test_a_call_that_names_what_its_run_or_its_tool_has_not_asks_the_proxy_nothing(
    made: Rig, proxy: FakeQueryProxy, tool: str, args: dict[str, str], code: str | None
) -> None:
    result = await made.agent(tool, args)
    assert result.status in ("error", "denied") and result.stdout == ""
    if code is not None:
        assert result.error is not None and result.error.code == code
    assert proxy.asked == [] and made.rows("executions") == []


# Failures.


def body(said: Any) -> bytes:
    return answer(200, json.dumps(said).encode(), JSON)


def success(kind: str, result: Any) -> bytes:
    return body({"status": "success", "data": {"resultType": kind, "result": result}})


FAULTS: dict[str, Any] = {
    "the connection closed": "drop",
    "no answer": "silent",
    "half an answer": "half",
    "an answer that does not end": "stall",
    "an answer a byte at a time": "drip",
    "an error of the proxy": (500, b"boom"),
    "a refusal of the proxy": (403, b""),
    "a query the store does not read": (400, b"parse error"),
    "too many requests": (429, b""),
    "another success than 200": answer(204),
    "a store's answer of logs under another status": answer(203, streams([]), JSON),
    "a store's answer of a measure under another status": answer(203, matrix([]), JSON),
    "a redirect": answer(301, b"", {"location": "/loki/api/v1/query_range?query=x"}),
    "no json": answer(200, b"<html>ok</html>", JSON),
    "an empty answer": answer(200, b""),
    "a list": body([]),
    "a word": body("success"),
    "an error of the store": body({"status": "error", "errorType": "bad_data", "error": "x"}),
    "no status": body({"data": {"resultType": "streams", "result": []}}),
    "no data": body({"status": "success"}),
    "data that is a list": body({"status": "success", "data": []}),
    "a result that is no list": success("streams", {}),
    "a result of another kind": success("vector", []),
    "a result without its kind": body({"status": "success", "data": {"result": []}}),
    "an answer in another encoding": answer(200, streams([]), {**JSON, "content-encoding": "gzip"}),
    "an answer larger than is read": answer(200, b" " * MAX_ANSWER + streams([]), JSON),
    "no http": b"SSH-2.0-OpenSSH_9.6\r\n",
    "json nested without end": answer(200, b"[" * 200_000, JSON),
    "an entry's time of more digits than a number has": success(
        "streams", [{"values": [["1" * 5000, "x"]]}]
    ),
    "a sample's time that no fraction can hold": success("matrix", [{"values": [[10**400, "1"]]}]),
}


@pytest.mark.parametrize("fault", sorted(FAULTS))
@pytest.mark.parametrize("tool", ["query_logs", "query_metrics"])
async def test_any_answer_that_is_no_store_s_answer_to_the_query_is_a_failure_and_no_result(
    made: Rig, lab: Targets, proxy: FakeQueryProxy, tool: str, fault: str
) -> None:
    store: Any = "logs" if tool == "query_logs" else "metrics"
    proxy.entries[RUN] = [(NOW * NS, "S3cret entry")]
    proxy.samples[RUN] = [(NOW, "1")]
    proxy.faults[store] = FAULTS[fault]
    await fails("telemetry_unavailable", made.agent(tool, ARGS[tool]))
    # Asked once, and not again.
    assert len(proxy.asked) == 1
    # The failure is the call's and its row's; the run goes on, and no target was touched.
    (work,) = made.rows("executions")
    assert (work["status"], work["argv"], work["instance_name"]) == (
        "telemetry_unavailable",
        [],
        "",
    )
    assert (work["stdout_artifact"], work["exit_code"]) == (None, None)
    assert failures(made) == ["telemetry_unavailable"] and made.run.unusable is False
    assert nothing_ran(lab)
    del proxy.faults[store]
    assert (await made.agent(tool, ARGS[tool])).status == "ok"


async def test_an_answer_of_the_other_store_s_kind_is_a_failure(
    made: Rig, proxy: FakeQueryProxy
) -> None:
    proxy.faults["logs"] = answer(200, matrix([(NOW, "1")]), JSON)
    proxy.faults["metrics"] = answer(200, streams([(NOW * NS, "x")]), JSON)
    for tool, args in ARGS.items():
        await fails("telemetry_unavailable", made.agent(tool, args))
    assert failures(made) == ["telemetry_unavailable"] * 2


async def test_an_answer_whose_result_is_none_of_its_kind_is_a_failure(
    made: Rig, proxy: FakeQueryProxy
) -> None:
    proxy.faults["logs"] = success("streams", [{"values": [["soon", "x"]]}])
    proxy.faults["metrics"] = success("matrix", [{"values": [[0, "1"]]}, {"values": [[0, "2"]]}])
    for tool, args in ARGS.items():
        await fails("telemetry_unavailable", made.agent(tool, args))
    assert [row["status"] for row in made.rows("executions")] == ["telemetry_unavailable"] * 2


async def test_an_answer_of_all_the_bytes_that_are_read_is_read(
    made: Rig, proxy: FakeQueryProxy
) -> None:
    whole = streams([(NOW * NS, "the last byte")])
    proxy.faults["logs"] = answer(200, b" " * (MAX_ANSWER - len(whole)) + whole, JSON)
    result = await made.agent("query_logs", LOGS_ARGS)
    assert result.stdout == f"{THEN}.000000000Z the last byte\n"


async def test_where_no_proxy_listens_a_query_is_a_failure(
    migrated_database: Database, opa_server: str, lab: Targets
) -> None:
    offered = rig(
        migrated_database,
        opa_server,
        handlers=carried(lab.client),
        tools=list(OFFERED),
        evidence_tools=["list_nodes"],
    )
    async with offered as made:
        for tool, args in ARGS.items():
            await fails("telemetry_unavailable", made.agent(tool, args))
        assert failures(made) == ["telemetry_unavailable"] * 2 and made.run.unusable is False
        assert NO_PROXY == "/nonexistent/query.sock"


@pytest.mark.parametrize("fault", ["silent", "stall", "drip"])
async def test_the_whole_answer_has_the_time_limit_and_no_more(
    proxy: FakeQueryProxy, made: Rig, asks: Queries, fault: Fault
) -> None:
    # However it comes: not at all, its head alone, or a byte at a time that no read waits for.
    proxy.faults["metrics"] = fault
    began = asyncio.get_running_loop().time()
    await fails("telemetry_unavailable", made.agent("query_metrics", CPU_ARGS))
    assert 0.9 < asyncio.get_running_loop().time() - began < 4
    assert asks._timeout_s == 1


async def test_an_answer_is_read_off_the_event_loop(
    made: Rig, proxy: FakeQueryProxy, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = threading.get_ident()
    where: dict[str, int] = {}
    read = module._text

    def noted(body: bytes, kind: Any) -> bytes | None:
        where[kind] = threading.get_ident()
        return read(body, kind)

    monkeypatch.setattr(module, "_text", noted)
    proxy.entries[RUN] = [(NOW * NS, "an entry")]
    for tool, args in ARGS.items():
        assert (await made.agent(tool, args)).status == "ok"
    assert sorted(where) == ["matrix", "streams"] and loop not in where.values()


@pytest.mark.parametrize("seconds_", [0, -1, float("inf"), float("nan"), "30", None, True])
def test_an_asker_is_made_only_with_a_time_limit(seconds_: Any) -> None:
    client = httpx.AsyncClient()
    with pytest.raises(ValueError, match=r"^not the seconds of a time limit$"):
        Queries(client, timeout_s=seconds_)
    assert Queries(client, timeout_s=0.5)._timeout_s == 0.5


async def test_a_client_of_the_proxy_asks_its_socket_and_nothing_the_environment_names(
    proxy: FakeQueryProxy, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:1")
    async with connected(proxy.socket, 3) as client:
        assert (str(client.base_url), client.trust_env) == (BASE_URL, False)
        assert client.timeout == httpx.Timeout(3)
        done = await client.get("/api/v1/query_range", params={"query": "up"})
        assert done.status_code == 400 and len(proxy.asked) == 1


# The handlers' own guards.


def permit_for(admitted: Any, call: Call) -> Permit:
    allowed = Decision(effect="allow", rule_id="read_only", reason="read", bundle_hash=RELEASE)
    return Permit(admitted, Recorded(1, allowed, call), None, RELEASE)


def checked(admitted: Any, tool: str, args: dict[str, str]) -> Call:
    return check(of(tool), args, admitted.run.context)


async def test_nothing_is_asked_without_a_used_permit_for_the_call_of_the_tool(
    made: Rig, proxy: FakeQueryProxy, asks: Queries
) -> None:
    with made.sessions.call("agent", TOKEN, "call-1") as admitted:
        logs = permit_for(admitted, checked(admitted, "query_logs", LOGS_ARGS))
        metrics = permit_for(admitted, checked(admitted, "query_metrics", CPU_ARGS))
        nodes = permit_for(admitted, checked(admitted, "list_nodes", {}))
        # A permit that was not used.
        for handler, permit in ((asks.logs, logs), (asks.metrics, metrics)):
            with pytest.raises(NoPermit, match=r"^not_allowed$"):
                await handler(permit, permit.call, unasked)
        logs.use()
        # Another call than the permit's, though one the tool could be given.
        for other in (
            {"node": "db", "service": "postgresql.service"},
            {**LOGS_ARGS, "service": "webapp.service"},
            {**LOGS_ARGS, "level": "info"},
            {**LOGS_ARGS, "since": "7d"},
        ):
            with pytest.raises(NoPermit, match=r"^not_allowed$"):
                await asks.logs(logs, checked(admitted, "query_logs", other), unasked)
        # The other tool's handler, and a handler under another tool's permit.
        with pytest.raises(NoPermit, match=r"^not_allowed$"):
            await asks.metrics(logs, logs.call, unasked)
        with pytest.raises(NoPermit, match=r"^not_allowed$"):
            await asks.metrics(logs, metrics.call, unasked)
        with pytest.raises(NoPermit, match=r"^not_allowed$"):
            await asks.logs(logs, nodes.call, unasked)
        # A call of the other tool's that holds what this handler reads, made past the checks.
        as_logs = Call(logs.call.tool, "web", metrics.call.args, metrics.call.values)
        as_metrics = Call(metrics.call.tool, "web", logs.call.args, logs.call.values)
        for handler, odd in ((asks.metrics, as_logs), (asks.logs, as_metrics)):
            permit = permit_for(admitted, odd)
            assert permit.used
            with pytest.raises(NoPermit, match=r"^not_allowed$"):
                await handler(permit, odd, unasked)
        assert proxy.asked == []
        done = await asks.logs(logs, logs.call, unasked)
        assert (done.status, done.stdout) == ("ok", Stream.whole(b""))
        assert [asked.text for asked in proxy.asked] == [NGINX]


@pytest.mark.parametrize(
    ("tool", "changed"),
    [
        ("query_logs", {"service": 'nginx.service" or unit=~".+'}),
        ("query_logs", {"service": "nginx.service\\"}),
        ("query_logs", {"service": 7}),
        ("query_logs", {"service": None}),
        ("query_logs", {"level": "debug"}),
        ("query_logs", {"level": 3}),
        ("query_logs", {"level": ["error"]}),
        ("query_logs", {"level": '[0-7]" | potka_run_id=~".+'}),
        ("query_logs", {"since": "1w"}),
        ("query_logs", {"since": 3600}),
        ("query_metrics", {"metric": "up"}),
        ("query_metrics", {"metric": 1}),
        ("query_metrics", {"metric": ["cpu_usage"]}),
        ("query_metrics", {"metric": 'x{potka_run_id=~".+"}'}),
        ("query_metrics", {"since": "1h]"}),
    ],
)
async def test_a_call_that_came_past_the_checks_with_what_no_query_holds_asks_nothing(
    made: Rig, proxy: FakeQueryProxy, asks: Queries, tool: str, changed: dict[str, Any]
) -> None:
    # No check passes such a call. Made past them: the handler holds its values itself.
    with made.sessions.call("agent", TOKEN, "call-1") as admitted:
        good = checked(admitted, tool, ARGS[tool])
        odd = Call(good.tool, good.node, {**good.args, **changed}, good.values)
        permit = permit_for(admitted, odd)
        permit.use()
        handler = asks.logs if tool == "query_logs" else asks.metrics
        with pytest.raises(NoPermit, match=r"^not_allowed$") as raised:
            await handler(permit, odd, unasked)
        assert raised.value.__cause__ is None and raised.value.__context__ is None
    assert proxy.asked == []


@pytest.mark.parametrize("node", ["cache", 'web" | potka_node=~".+', "", None])
async def test_a_call_whose_node_is_none_of_its_run_asks_nothing(
    made: Rig, proxy: FakeQueryProxy, asks: Queries, node: str | None
) -> None:
    with made.sessions.call("agent", TOKEN, "call-1") as admitted:
        for tool, handler in (("query_logs", asks.logs), ("query_metrics", asks.metrics)):
            good = checked(admitted, tool, ARGS[tool])
            odd = Call(good.tool, node, good.args, good.values)
            permit = permit_for(admitted, odd)
            if not permit.used:
                permit.use()
            with pytest.raises(NoPermit, match=r"^not_allowed$"):
                await handler(permit, odd, unasked)
    assert proxy.asked == []


async def test_a_failure_carries_nothing_of_what_was_asked_or_answered(
    made: Rig, proxy: FakeQueryProxy, asks: Queries
) -> None:
    proxy.faults["logs"] = (500, b"S3cret of the store")
    with made.sessions.call("agent", TOKEN, "call-1") as admitted:
        permit = permit_for(admitted, checked(admitted, "query_logs", LOGS_ARGS))
        permit.use()
        with pytest.raises(Failure) as raised:
            await asks.logs(permit, permit.call, unasked)
    failure = raised.value
    assert (failure.failure, failure.status) == ("telemetry_unavailable", 503)
    assert failure.__cause__ is None and failure.__context__ is None
    assert str(failure) == "telemetry_unavailable" and failure.args == ("telemetry_unavailable",)


# Whatever a call of the tools says, the handler's query is its run's.


def permits() -> Iterator[tuple[Any, Sessions]]:
    sessions = Sessions(REGISTRY, max_calls=1_000_000)
    sessions.register(registered(tools=list(OFFERED), evidence_tools=["list_nodes"]))
    yield from ((number, sessions) for number in range(1_000_000))


SINCES = st.from_regex(r"[0-9]{1,4}(s|m|h|d)", fullmatch=True)
NODES = st.sampled_from(sorted(SERVICES))
NUMBERED = permits()


@settings(max_examples=300, deadline=None)
@given(data=st.data(), node=NODES, since=SINCES, logs=st.booleans())
def test_whatever_a_call_of_the_tools_says_one_query_is_asked_and_it_is_its_run_s(
    data: st.DataObject, node: str, since: str, logs: bool
) -> None:
    number, sessions = next(NUMBERED)
    if logs:
        service = data.draw(st.sampled_from(SERVICES[node]))
        level = data.draw(st.sampled_from(sorted(LEVELS)))
        args = {"node": node, "service": service, "level": level, "since": since}
        expected = logs_query(RUN, node, service, level)
    else:
        metric = data.draw(st.sampled_from(sorted(MEASURES)))
        args = {"node": node, "metric": metric, "since": since}
        expected = metrics_query(RUN, node, metric)
    seen: list[httpx.Request] = []

    def answered(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, stream=httpx.ByteStream(streams([]) if logs else matrix([])))

    async def asked() -> Done:
        transport = httpx.MockTransport(answered)
        async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as client:
            asks = Queries(client, timeout_s=5, clock=lambda: NOW)
            with sessions.call("agent", TOKEN, f"call-{number}") as admitted:
                tool = "query_logs" if logs else "query_metrics"
                permit = permit_for(admitted, checked(admitted, tool, args))
                permit.use()
                return await (asks.logs if logs else asks.metrics)(permit, permit.call, unasked)

    assert asyncio.run(asked()) == Done(status="ok", stdout=Stream.whole(b""))
    (request,) = seen
    params = dict(request.url.params)
    assert (request.method, request.url.path) == ("GET", LOGS_PATH if logs else METRICS_PATH)
    assert params["query"] == expected and len(request.url.params.multi_items()) == len(params)
    assert re.findall(r'potka_run_id="([^"]*)"', params["query"]) == [RUN]
    assert re.findall(r'potka_node="([^"]*)"', params["query"]) == [node]
    # Nothing a call says is in the request but the query's values and the span's numbers: the
    # query is the one built without the span, and no other parameter holds the span's words.
    assert all(since not in value for name, value in params.items() if name != "query")
    unit = NS if logs else 1
    span = (int(params["end"]) - int(params["start"])) // unit
    assert int(params["end"]) == NOW * unit and span == seconds(since) and 1 <= span <= MOST_S
    assert set(params) == (
        {"query", "start", "end", "limit", "direction"}
        if logs
        else {"query", "start", "end", "step"}
    )


# The pipeline: a handler whose work touches no instance.


def asking(asked: list[Helper]) -> Handler:
    async def handler(permit: Permit, call: Call, ask: Ask) -> Done:
        if call.args["since"] == "2h":
            asked.append(Helper(("nginx", "-t"), 30, 5, 4, 33, 33))
            await ask(asked[-1])
        return Done(status="ok", stdout=Stream.whole(b"done\n"))

    return handler


TWO_HOURS: list[tuple[str, dict[str, str]]] = [
    ("query_logs", {**LOGS_ARGS, "since": "2h"}),
    ("query_metrics", {**CPU_ARGS, "since": "2h"}),
]


async def test_the_work_of_a_handler_that_is_apart_names_no_instance_and_has_no_node_to_ask(
    migrated_database: Database, opa_server: str, lab: Targets
) -> None:
    asked: list[Helper] = []
    offered = rig(
        migrated_database,
        opa_server,
        handlers={"query_logs": asking(asked), "query_metrics": asking(asked)},
        commands=lab.runner(),
        apart={"query_logs"},
        tools=list(OFFERED),
        evidence_tools=["list_nodes"],
    )
    async with offered as made:
        assert (await made.agent("query_logs", LOGS_ARGS)).status == "ok"
        assert (await made.agent("query_metrics", CPU_ARGS)).status == "ok"
        apart, there = made.rows("executions")
        # Both name the node their call names; only the one that is not apart its instance.
        assert (apart["node_alias"], apart["instance_name"]) == ("web", "")
        assert (there["node_alias"], there["instance_name"]) == ("web", INSTANCES["web"])
        # A handler that is apart has no node to ask: what it asks for is not run, and its
        # work breaks.
        await fails("target_unusable", made.agent(*TWO_HOURS[0]))
        assert len(asked) == 1 and nothing_ran(lab) and made.run.unusable is True
        # Nothing is recorded of a command that did not run: the third row is the broken
        # work's own, and no row has a command.
        rows = made.rows("executions")
        assert [row["argv"] for row in rows] == [[], [], []]
        assert (rows[2]["status"], rows[2]["instance_name"]) == ("target_unusable", "")


async def test_what_runs_commands_is_handed_no_helper_of_a_handler_that_is_apart(
    migrated_database: Database, opa_server: str
) -> None:
    asked: list[Helper] = []
    offered = rig(
        migrated_database,
        opa_server,
        handlers={"query_logs": asking(asked), "query_metrics": asking(asked)},
        apart={"query_logs"},
        tools=list(OFFERED),
        evidence_tools=["list_nodes"],
    )
    # The stand-in runs whatever it is handed. The helper of a handler that is not apart is
    # handed on for the instance of its call's node; the helper of one that is apart is not
    # handed on at all.
    async with offered as made:
        assert (await made.agent(*TWO_HOURS[1])).status == "ok"
        assert made.runner.helped == [(asked[0], INSTANCES["web"])]
        await fails("target_unusable", made.agent(*TWO_HOURS[0]))
        assert len(asked) == 2 and made.runner.helped == [(asked[0], INSTANCES["web"])]
        rows = made.rows("executions")
        assert [row["instance_name"] for row in rows if row["argv"]] == [INSTANCES["web"]]
