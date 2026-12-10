"""The tests' query proxy: what it answers, what it refuses and what it keeps."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from potka_core.client import async_client
from potka_testing.query_proxy import (
    DRIP_S,
    PARAMS,
    PATHS,
    FakeQueryProxy,
    Fault,
    Query,
    matrix,
    streams,
)
from potka_testing.registrations import OTHER_RUN, RUN

pytestmark = pytest.mark.anyio
LOGS = "/loki/api/v1/query_range"
METRICS = "/api/v1/query_range"
OWN = f'potka_run_id="{RUN}"'
OF_RUN = '{a="b"} | ' + OWN + ' | potka_node="web"'
SERIES = "up{" + OWN + ',potka_node="web"}'


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
async def proxy(tmp_path: Path) -> AsyncIterator[FakeQueryProxy]:
    async with FakeQueryProxy(tmp_path) as fake:
        yield fake


@pytest.fixture
async def client(proxy: FakeQueryProxy) -> AsyncIterator[httpx.AsyncClient]:
    async with async_client(proxy.socket, timeout=2.0) as made:
        yield made


def logs(query: str = OF_RUN, **more: str) -> dict[str, str]:
    said = {"query": query, "start": "0", "end": "9", "limit": "10", "direction": "backward"}
    return {**said, **more}


def metrics(query: str = SERIES, **more: str) -> dict[str, str]:
    return {"query": query, "start": "0", "end": "9", "step": "15", **more}


def test_the_two_answers_have_the_stores_forms() -> None:
    assert json.loads(streams([(5, "a"), (7, "b")])) == {
        "status": "success",
        "data": {
            "resultType": "streams",
            "result": [
                {"stream": {"service_name": "unknown_service"}, "values": [["5", "a"], ["7", "b"]]}
            ],
            "stats": {},
        },
    }
    assert json.loads(matrix([(5.5, "1"), (20, "NaN")])) == {
        "status": "success",
        "data": {
            "resultType": "matrix",
            "result": [{"metric": {}, "values": [[5.5, "1"], [20, "NaN"]]}],
        },
    }
    # Nothing found is a result without a stream or a series.
    assert json.loads(streams([]))["data"]["result"] == []
    assert json.loads(matrix([]))["data"]["result"] == []
    assert dict(PATHS) == {LOGS: "logs", METRICS: "metrics"}
    assert {store: sorted(names) for store, names in PARAMS.items()} == {
        "logs": ["direction", "end", "limit", "query", "start"],
        "metrics": ["end", "query", "start", "step"],
    }


async def test_a_query_is_answered_with_what_was_collected_of_its_run_and_kept(
    proxy: FakeQueryProxy, client: httpx.AsyncClient
) -> None:
    proxy.entries[RUN] = [(3, "c"), (1, "a"), (2, "b")]
    proxy.entries[OTHER_RUN] = [(9, "another run's")]
    proxy.samples[RUN] = [(1, "0.5")]
    proxy.samples[OTHER_RUN] = [(1, "99")]
    found = await client.get(LOGS, params=logs())
    assert (found.status_code, found.headers["content-type"]) == (200, "application/json")
    assert found.json()["data"]["result"][0]["values"] == [["3", "c"], ["2", "b"], ["1", "a"]]
    # The oldest first when that is asked for, and no more than the limit.
    forward = await client.get(LOGS, params=logs(direction="forward", limit="2"))
    assert forward.json()["data"]["result"][0]["values"] == [["1", "a"], ["2", "b"]]
    newest = await client.get(LOGS, params=logs(limit="1"))
    assert newest.json()["data"]["result"][0]["values"] == [["3", "c"]]
    measured = await client.get(METRICS, params=metrics())
    assert measured.json()["data"]["result"] == [{"metric": {}, "values": [[1, "0.5"]]}]
    # A run of which nothing was collected.
    none = OF_RUN.replace(RUN, "01JE4Z7Q8M5T2V9X3B6C1D0F4J")
    assert (await client.get(LOGS, params=logs(none))).json()["data"]["result"] == []
    # What a query says after the filter is not read.
    more = await client.get(LOGS, params=logs(OF_RUN + ' | json | unit="x"', limit="1"))
    assert more.json()["data"]["result"][0]["values"] == [["3", "c"]]
    rate = "sum(rate(up{" + OWN + ',potka_node="web",state="idle"}[2m]))'
    assert len((await client.get(METRICS, params=metrics(rate))).json()["data"]["result"]) == 1
    assert [(asked.store, asked.method, asked.path) for asked in proxy.asked] == [
        ("logs", "GET", LOGS),
        ("logs", "GET", LOGS),
        ("logs", "GET", LOGS),
        ("metrics", "GET", METRICS),
        ("logs", "GET", LOGS),
        ("logs", "GET", LOGS),
        ("metrics", "GET", METRICS),
    ]
    first = proxy.asked[0]
    assert isinstance(first, Query) and first.text == OF_RUN and dict(first.params) == logs()
    assert first.headers["host"] == "potka"
    assert (proxy.refused, proxy.unfiltered) == ([], [])


@pytest.mark.parametrize(
    "query",
    [
        '{a="b"}',
        "up",
        'up{potka_run_id=~".+"}',
        'up{potka_run_id="short"}',
        'up{potka_run_id=""}',
        f'up{{potka_run_id="{RUN}"}} or up{{potka_run_id="{OTHER_RUN}"}}',
        "",
        # The run without the node, and the node before the run.
        '{a="b"} | ' + OWN,
        "up{" + OWN + "}",
        '{a="b"} | potka_node="web" | ' + OWN,
        'up{potka_node="web",' + OWN + "}",
        # The filter after something else, in a second selector, or in a value.
        '{a="b"} | json | ' + OWN + ' | potka_node="web"',
        'up{a="b",' + OWN + ',potka_node="web"}',
        "up{" + OWN + ',potka_node="web"} or up{a="b"}',
        '{a="' + OWN + ' | potka_node=web"}',
        # The filter twice, the second time for any run.
        OF_RUN + ' | potka_run_id=~".+"',
        SERIES + ' or up{potka_run_id=~".+",potka_node="web"}',
        OF_RUN.replace(RUN, OTHER_RUN) + " | " + OWN,
    ],
)
async def test_a_query_that_is_not_held_to_one_run_is_refused_and_kept_apart(
    proxy: FakeQueryProxy, client: httpx.AsyncClient, query: str
) -> None:
    proxy.entries[RUN] = [(1, "a")]
    proxy.samples[RUN] = [(1, "1")]
    for path, params in ((LOGS, logs(query)), (METRICS, metrics(query))):
        refused = await client.get(path, params=params)
        assert (refused.status_code, refused.content) == (400, b"parse error")
    assert [asked.text for asked in proxy.unfiltered] == [query, query]
    assert len(proxy.asked) == 2


async def test_what_is_no_query_of_the_two_is_refused_as_the_proxy_refuses_it(
    proxy: FakeQueryProxy, client: httpx.AsyncClient
) -> None:
    for method, path in (
        ("POST", "/loki/api/v1/push"),
        ("POST", LOGS),
        ("POST", "/api/v1/write"),
        ("POST", "/api/v1/admin/tsdb/delete_series"),
        ("DELETE", "/loki/api/v1/delete"),
        ("PUT", METRICS),
        ("GET", "/api/v1/status/config"),
        ("GET", "/loki/api/v1/query_range/"),
        ("GET", "/"),
    ):
        refused = await client.request(method, path, params=logs())
        assert refused.status_code == 403
    assert len(proxy.refused) == 9 and proxy.refused[0] == ("POST", "/loki/api/v1/push")
    assert proxy.asked == []


async def test_a_query_with_other_parameters_than_its_store_s_is_refused(
    proxy: FakeQueryProxy, client: httpx.AsyncClient
) -> None:
    less = {name: value for name, value in logs().items() if name != "limit"}
    twice = [*logs().items(), ("query", OF_RUN)]
    asked: tuple[tuple[str, Any], ...] = (
        (LOGS, less),
        (LOGS, logs(step="15")),
        (LOGS, twice),
        (LOGS, {}),
        (METRICS, metrics(limit="1")),
        (METRICS, logs()),
        (LOGS, metrics()),
    )
    for path, params in asked:
        refused = await client.get(path, params=params)
        assert (refused.status_code, refused.content) == (400, b"bad parameters"), params
    assert len(proxy.asked) == 7 and proxy.unfiltered == []


async def test_a_store_can_be_made_to_fail_as_a_test_says(
    proxy: FakeQueryProxy, client: httpx.AsyncClient
) -> None:
    proxy.faults["logs"] = (500, b"boom")
    failed = await client.get(LOGS, params=logs())
    assert (failed.status_code, failed.content) == (500, b"boom")
    # The other store answers.
    assert (await client.get(METRICS, params=metrics())).status_code == 200
    proxy.faults["logs"] = b"HTTP/1.1 200 OK\r\ncontent-length: 2\r\n\r\nhi"
    assert (await client.get(LOGS, params=logs())).content == b"hi"
    cut: tuple[Fault, ...] = ("drop", "half")
    for fault in cut:
        proxy.faults["logs"] = fault
        with pytest.raises(httpx.HTTPError):
            await client.get(LOGS, params=logs())
    held: tuple[Fault, ...] = ("silent", "stall")
    for fault in held:
        proxy.faults["logs"] = fault
        with pytest.raises(httpx.ReadTimeout):
            await client.get(LOGS, params=logs(), timeout=0.3)
    # A byte at a time: no read waits long, and the answer has no end.
    proxy.faults["logs"] = "drip"
    began = asyncio.get_running_loop().time()
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(1):
            await client.get(LOGS, params=logs(), timeout=3 * DRIP_S)
    assert asyncio.get_running_loop().time() - began >= 1
    assert len(proxy.asked) == 8 and proxy.errors == []


async def test_an_error_of_its_own_is_kept_and_raised_when_it_is_left(tmp_path: Path) -> None:
    with pytest.raises(AssertionError, match=r"^the query proxy of the tests broke: \["):
        async with FakeQueryProxy(tmp_path) as fake, async_client(fake.socket) as client:
            fake.entries[RUN] = [(1, "a")]
            # A limit that is no number is none a query of the executor's has.
            with pytest.raises(httpx.HTTPError):
                await client.get(LOGS, params=logs(limit="many"))
            assert len(fake.errors) == 1 and isinstance(fake.errors[0], ValueError)


async def test_a_request_that_is_held_is_ended_when_the_proxy_is_left(tmp_path: Path) -> None:
    held: Any = None
    async with FakeQueryProxy(tmp_path) as fake, async_client(fake.socket) as client:
        fake.faults["metrics"] = "silent"
        held = asyncio.ensure_future(client.get(METRICS, params=metrics(), timeout=30))
        while not fake.asked:
            await asyncio.sleep(0.01)
    assert fake.errors == []
    with pytest.raises((httpx.HTTPError, asyncio.CancelledError)):
        await asyncio.wait_for(held, 5)
