"""What the services have in common: the answers, the start's event, the readiness."""

from __future__ import annotations

import asyncio
import contextlib
import gc
import logging
import tempfile
import threading
import time
from collections.abc import AsyncIterator, Callable, Coroutine, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar

import fastapi
import httpx
import pytest
import starlette.exceptions
from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from potka_core.bodies import Model
from potka_core.client import BASE_URL, async_client
from potka_core.orchestrator import Orchestrator
from potka_core.service import (
    NoResult,
    OneAtATime,
    Probe,
    Standing,
    application,
    asked,
    now,
)
from potka_testing.orchestrator import FakeOrchestrator

pytestmark = pytest.mark.anyio
SENT = "a-text-that-was-sent"
HTTP = {"fastapi": fastapi.HTTPException, "starlette": starlette.exceptions.HTTPException}
"""The framework's own error, which holds a text, and the class it is made from."""
LOG = logging.getLogger("potka.tests.service")
NOT_TAKEN = (503, {"status": "not ready", "reason": "start_event_not_taken"})
READY = (200, {"status": "ready"})


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class Named(Model):
    """A request of the tests."""

    name: str


class Own(NoResult):
    """The words of a service of the tests."""

    STATUS: ClassVar[Mapping[str, int]] = {
        **NoResult.STATUS,
        "no_poll": 404,
        "database_unavailable": 503,
    }


@dataclass
class Served:
    """A service of the tests, and the orchestrator it asks."""

    standing: Standing
    fake: FakeOrchestrator
    http: httpx.AsyncClient

    async def look(self) -> tuple[int, Any]:
        return said(await self.http.get("/readyz"))


def said(answer: httpx.Response) -> tuple[int, Any]:
    return answer.status_code, answer.json()


def routes(app: FastAPI, standing: Standing) -> None:
    @app.post("/named")
    async def named(request: Request) -> Response:
        await standing.known()
        return Response((await asked(Named, request, 40)).name)

    @app.post("/raises/{kind}/{status}")
    async def raises(kind: str, status: int) -> Response:
        raise HTTP[kind](status, SENT)

    @app.post("/fails/{how}")
    async def fails(how: str) -> Response:
        if how == "framework":
            raise RequestValidationError([{"loc": ("body",), "msg": SENT, "input": SENT}])
        if how == "broken":
            raise RuntimeError(SENT)
        raise Own(how)


@contextlib.asynccontextmanager
async def served(
    probes: Mapping[str, Probe] | None = None, *, fault: Any = None
) -> AsyncIterator[Served]:
    with tempfile.TemporaryDirectory(prefix="potka-") as directory:
        async with FakeOrchestrator(Path(directory)) as fake, async_client(fake.socket) as client:
            if fault is not None:
                fake.faults["event"] = fault
            standing = Standing("inject", Orchestrator(client, 2.0), probes or {}, LOG)
            app = application(standing)
            routes(app, standing)
            transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
            async with (
                standing.running(),
                httpx.AsyncClient(transport=transport, base_url=BASE_URL) as http,
            ):
                yield Served(standing, fake, http)


async def until(reached: Callable[[], object]) -> None:
    for _ in range(500):
        if reached():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("it did not come to that")


def fails() -> None:
    raise RuntimeError(SENT)


# The answers.


async def test_an_answer_that_is_no_result_is_one_word_and_nothing_of_the_request() -> None:
    async with served() as service:
        http = service.http
        assert said(await http.get("/healthz")) == (200, {"status": "ok"})
        for how, answer in {
            "no_poll": (404, {"detail": "no_poll"}),
            "bad_request": (422, {"detail": "bad_request"}),
            "call_in_flight": (409, {"detail": "call_in_flight"}),
            "database_unavailable": (503, {"failure": "database_unavailable"}),
            "events_unavailable": (503, {"failure": "events_unavailable"}),
            "framework": (422, {"detail": "bad_request"}),
            "broken": (500, {"detail": "internal_error"}),
            # A word that is none of the list is an error of the service's own.
            SENT: (500, {"detail": "internal_error"}),
        }.items():
            assert said(await http.post(f"/fails/{how}")) == answer
        # An error that a route or the framework raises with a text of its own.
        for kind in HTTP:
            for status, fixed in {
                400: (422, {"detail": "bad_request"}),
                404: (404, {"detail": "not_found"}),
                405: (405, {"detail": "method_not_allowed"}),
                413: (422, {"detail": "bad_request"}),
                500: (500, {"detail": "internal_error"}),
                503: (500, {"detail": "internal_error"}),
            }.items():
                assert said(await http.post(f"/raises/{kind}/{status}")) == fixed, (kind, status)
        for method, path, answer in (
            ("GET", f"/{SENT}", (404, {"detail": "not_found"})),
            ("POST", "/named/", (404, {"detail": "not_found"})),
            ("GET", f"/named?{SENT}", (405, {"detail": "method_not_allowed"})),
            ("GET", "/docs", (404, {"detail": "not_found"})),
            ("GET", "/redoc", (404, {"detail": "not_found"})),
            ("GET", "/openapi.json", (404, {"detail": "not_found"})),
        ):
            assert said(await http.request(method, path)) == answer, path


def test_a_word_is_one_of_its_service_s_list() -> None:
    error = Own("no_poll")
    assert (error.word, error.status, str(error)) == ("no_poll", 404, "no_poll")
    for kind, word in ((NoResult, "no_poll"), (Own, SENT)):
        with pytest.raises(ValueError, match="not a word of the closed list"):
            kind(word)


async def test_a_body_is_read_as_its_model_and_to_its_limit() -> None:
    async with served() as service:
        good = b'{"name": "web"}'
        answer = await service.http.post("/named", content=good + b" " * (40 - len(good)))
        assert (answer.status_code, answer.text) == (200, "web")
        for body in (b"", b'{"name": 1}', good + b" " * (41 - len(good)), SENT.encode()):
            answer = await service.http.post("/named", content=body)
            assert said(answer) == (422, {"detail": "bad_request"})


# The start's event.


async def test_the_start_s_event_names_the_start_and_is_sent_until_it_is_taken() -> None:
    async with served(fault=(500, b"")) as service:
        fake = service.fake
        assert not await service.standing.started()
        sent = len(fake.requests)
        assert await service.look() == NOT_TAKEN
        # No work is taken before it, whatever the request holds.
        answer = await service.http.post("/named", content=b'{"name": "web"}')
        assert said(answer) == (503, {"failure": "events_unavailable"})
        assert fake.requests == [("POST", "/events")] * (sent + 2) and fake.taken == []
        del fake.faults["event"]
        assert (await service.http.post("/named", content=b'{"name": "web"}')).status_code == 200
        assert await service.look() == READY
        assert len(fake.requests) == sent + 3
        (event,) = fake.taken
        assert (event.type, event.source) == ("potka.inject.started", "/potka/inject")
        assert (event.data, event.subject) == ({"boot": service.standing.boot}, None)


async def test_who_waits_while_the_event_is_sent_takes_its_answer() -> None:
    async with served(fault="silent") as service:
        await until(lambda: service.fake.requests)
        began = time.monotonic()
        looks = await asyncio.gather(service.look(), service.standing.started())
        assert looks == [NOT_TAKEN, False]
        assert time.monotonic() - began < 3 and len(service.fake.requests) == 1
        began = time.monotonic()
        # Who still asks does not hold the stop.
        look = asyncio.ensure_future(service.look())
        await until(lambda: len(service.fake.requests) == 2)
    assert time.monotonic() - began < 1.5
    with pytest.raises(asyncio.CancelledError):
        await look


async def test_a_start_s_event_without_an_answer_does_not_hold_the_stop() -> None:
    async with served(fault="silent") as service:
        await until(lambda: service.fake.requests)
        began = time.monotonic()
    assert time.monotonic() - began < 1.5


# The readiness.


async def test_the_first_that_does_not_answer_is_the_reason_and_a_change_is_logged_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    down = {"incus_unavailable", "database_unavailable"}

    def probe(word: str) -> Probe:
        return lambda: fails() if word in down else None

    probes = {word: probe(word) for word in ("incus_unavailable", "database_unavailable")}
    async with served(probes) as service:
        assert await service.standing.started()
        with caplog.at_level(logging.INFO, logger=LOG.name):
            for word in probes:
                for _ in range(2):
                    answer = (503, {"status": "not ready", "reason": word})
                    assert await service.look() == answer
                down.remove(word)
            assert [await service.look() for _ in range(2)] == [READY] * 2
    assert [record.getMessage() for record in caplog.records] == [
        "not ready: incus_unavailable (RuntimeError)",
        "not ready: database_unavailable (RuntimeError)",
        "ready",
    ]


async def test_one_look_at_a_time_asks_each_side_at_once_off_the_loop() -> None:
    together, go = threading.Barrier(2, timeout=5), threading.Event()
    where: list[int] = []

    def side() -> None:
        where.append(threading.get_ident())
        together.wait()
        go.wait(5)

    async with served({"a": side, "b": side}) as service:
        assert await service.standing.started()
        looks = [asyncio.ensure_future(service.look()) for _ in range(4)]
        await until(lambda: len(where) == 2)
        # One who asked goes away: the look goes on for the others.
        looks[0].cancel()
        await asyncio.sleep(0.05)
        go.set()
        assert await asyncio.gather(*looks[1:]) == [READY] * 3
        assert len(set(where)) == 2 and threading.get_ident() not in where
        assert await service.look() == READY and len(where) == 4


# One request of a run, and the time.


async def test_a_run_has_one_work_at_a_time_and_another_run_its_own() -> None:
    runs = OneAtATime()
    go = {"one": threading.Event(), "two": threading.Event()}
    done: list[str] = []

    def work(run_id: str) -> Callable[[], Coroutine[Any, Any, str]]:
        async def worked() -> str:
            await asyncio.to_thread(go[run_id].wait, 10)
            done.append(run_id)
            return run_id

        return worked

    async def refused(run_id: str) -> None:
        with pytest.raises(NoResult, match="call_in_flight"):
            await runs.run(run_id, work(run_id))

    first, second = (asyncio.ensure_future(runs.run(one, work(one))) for one in go)
    await asyncio.sleep(0)
    for _ in range(2):
        # A refusal does not end the hold of the one that runs.
        await refused("one")
    go["two"].set()
    assert await second == "two"
    # Whoever asked goes away: the work goes on, and nothing is let in beside it.
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    await refused("one")
    assert done == ["two"]
    go["one"].set()
    await until(lambda: done == ["two", "one"])
    # Its last step was seen; its end comes right behind it.
    await asyncio.sleep(0)
    # Over is over at once, after a result and after an error.
    for _ in range(2):
        assert await runs.run("one", work("one")) == "one"

    async def broken() -> None:
        raise RuntimeError

    for _ in range(2):
        with pytest.raises(RuntimeError):
            await runs.run("one", broken)


async def test_over_is_when_no_run_has_work_and_ends_none_of_it() -> None:
    runs = OneAtATime()
    first, later = asyncio.Event(), asyncio.Event()

    async def broken() -> None:
        raise RuntimeError(SENT)

    def begin(run_id: str, work: Callable[[], Coroutine[Any, Any, Any]]) -> asyncio.Future[Any]:
        return asyncio.ensure_future(runs.run(run_id, work))

    async def turns() -> None:
        for _ in range(10):
            await asyncio.sleep(0)

    await runs.over()
    fails, held = begin("one", broken), begin("two", first.wait)
    await asyncio.sleep(0)
    over = asyncio.ensure_future(runs.over())
    with pytest.raises(RuntimeError):
        await fails
    await turns()
    assert not over.done()
    # Whoever gives up waiting ends no work.
    over.cancel()
    await turns()
    with pytest.raises(NoResult, match="call_in_flight"):
        await asyncio.wait_for(runs.run("two", first.wait), 5)
    # Work that begins while it waits is waited for too.
    over = asyncio.ensure_future(runs.over())
    await turns()
    begun = begin("three", later.wait)
    first.set()
    await turns()
    assert held.done() and not over.done()
    later.set()
    await asyncio.wait_for(over, 5)
    await turns()
    assert begun.done()


async def test_an_error_of_work_nobody_waits_for_is_not_the_loop_s_to_log() -> None:
    told: list[dict[str, Any]] = []
    asyncio.get_running_loop().set_exception_handler(lambda _, context: told.append(context))
    runs, go = OneAtATime(), asyncio.Event()

    async def breaks() -> None:
        await go.wait()
        raise RuntimeError(SENT)

    caller = asyncio.ensure_future(runs.run("one", breaks))
    await asyncio.sleep(0)
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    go.set()
    await runs.over()
    gc.collect()
    await asyncio.sleep(0)
    assert told == []


def test_a_moment_is_told_by_both_clocks() -> None:
    before = (datetime.now(UTC), time.monotonic_ns())
    moment = now()
    assert moment.utc.endswith("Z")
    assert before[0] <= datetime.fromisoformat(moment.utc) <= datetime.now(UTC)
    assert before[1] <= moment.monotonic_ns <= time.monotonic_ns()
