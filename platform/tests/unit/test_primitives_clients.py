"""The network probes with the real curl, nc and grep, against servers on this machine.

What the probe client would run is run here as it is, ``timeout`` included.
The two nodes of the run are two loopback addresses with one port, so that
a request which went to the wrong node, or to a host a URL names, shows.
"""

from __future__ import annotations

import contextlib
import json
import shutil
import socket
import subprocess
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import Any

import pytest
from potka_incus.inside import Ended, Execution, Inside
from potka_primitives import library
from potka_primitives.context import Described, Endpoint, Targets
from potka_testing.targets import asking, run

WEB, DB = "127.0.0.1", "127.0.0.2"
HOPS = {
    "/old": "/new",
    "/new": "http://shop.example:{port}/last",
    "/a": "/b",
    "/b": "/a",
    "/away": "http://example.org/x",
    "/other": "http://db:{port}/there",
    "/alias": "http://web:{port}/last",
}
# Answers that HTTP does not allow, or that are larger than a client takes.
RAW = {
    "/coding": b"HTTP/1.1 200 OK\r\nTransfer-Encoding: foo\r\n\r\nbody",
    "/header": b"HTTP/1.1 200 OK\r\nX-A: " + b"a" * 200_000 + b"\r\nContent-Length: 0\r\n\r\n",
    "/other-protocol": b"hello\r\n\r\n",
    "/moved": b"HTTP/1.1 301 M\r\nLocation: /last\r\nContent-Length: 300000\r\n\r\n",
}


@dataclass
class Servers:
    """The servers of the two nodes: their port, what they were asked, what they keep."""

    port: int = 0
    asked: list[tuple[str, str, str, str]] = field(default_factory=list)
    names: list[str] = field(default_factory=list)


def handler(servers: Servers, address: str) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_: Any) -> None:
            """Write nothing."""

        def note(self) -> None:
            said = (self.command, address, str(self.headers["Host"]), self.path)
            servers.asked.append(said)

        def answer(self, status: int, body: bytes = b"", location: str = "") -> None:
            self.send_response(status)
            if location:
                self.send_header("Location", location.format(port=servers.port))
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass  # The client gave up, as a test means it to.

        def do_GET(self) -> None:
            self.note()
            if self.path in HOPS:
                self.answer(301, location=HOPS[self.path])
            elif self.path in RAW:
                with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                    self.wfile.write(RAW[self.path])
                self.close_connection = True
            elif self.path == "/slow":
                time.sleep(0.5)
                self.answer(200, b"late\n")
            elif self.path == "/large":
                self.answer(200, b"hello\n" * 50_000)
            elif self.path == "/stream":
                # No length is announced, so only what has come tells that it is too much.
                self.send_response(200)
                self.end_headers()
                with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                    self.wfile.write(b"hello\n" * 1_000_000)
            elif self.path == "/drop":
                self.connection.close()
            elif self.path == "/names":
                self.answer(200, json.dumps(servers.names).encode())
            else:
                self.answer(200, b"one\nthree  3\n")

        def do_POST(self) -> None:
            self.note()
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path == "/names":
                servers.names.append(json.loads(body)["name"])
                self.answer(201)
            else:
                kind = self.headers["Content-Type"]
                self.answer(413 if len(body) > 1000 else 200, kind.encode() + b" " + body[:20])

    return Handler


@pytest.fixture
def servers() -> Iterator[Servers]:
    known = Servers()
    first = ThreadingHTTPServer((WEB, 0), handler(known, "web"))
    known.port = first.server_address[1]
    second = ThreadingHTTPServer((DB, known.port), handler(known, "db"))
    for server in (first, second):
        Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    yield known
    for server in (first, second):
        server.shutdown()
        server.server_close()


@pytest.fixture
def closed() -> Iterator[int]:
    """A port that is taken and at which nobody listens."""
    with socket.socket() as held:
        held.bind((WEB, 0))
        yield held.getsockname()[1]


@pytest.fixture
def silent() -> Iterator[int]:
    """A port at which connections are asked for and never taken: its queue is full."""
    with socket.socket() as held, contextlib.ExitStack() as waiting:
        held.bind((WEB, 0))
        held.listen(0)
        for _ in range(3):
            other = waiting.enter_context(socket.socket())
            other.setblocking(False)
            other.connect_ex(held.getsockname())
        yield held.getsockname()[1]


@pytest.fixture
def targets(servers: Servers, closed: int, silent: int, tmp_path: Path) -> Targets:
    names = ("ok", "slow", "large", "stream", "drop", "names", "upload")
    paths = {name: f"/{name}" for name in names}
    paths |= {name.strip("/"): name for name in (*HOPS, *RAW)}
    endpoints = {name: Endpoint("http", servers.port, path) for name, path in paths.items()}
    endpoints["closed"] = Endpoint("http", closed, "/")
    endpoints["silent"] = Endpoint("http", silent, "/")
    fake, made = run(
        asked_from=(),
        described={"web": Described(WEB, endpoints), "db": Described(DB)},
    )
    client = asking(fake)
    client.mkdir("/tmp")  # noqa: S108

    def really(inside: Inside, asked: Execution) -> Ended:
        # The file a pattern is looked for in lies in the stand-in: here it is a real one.
        argv = list(asked.argv)
        assert shutil.which(argv[3]) is not None, f"{argv[3]} is not on this machine"
        if argv[3] == "grep":
            kept = tmp_path / "answer"
            kept.write_bytes(inside.nodes[argv[-1]].content)
            argv[-1] = str(kept)
        environment = dict(asked.environment)
        ended = subprocess.run(argv, capture_output=True, env=environment, check=False)  # noqa: S603
        return Ended(ended.returncode, ended.stdout, ended.stderr)

    client.answer(really)
    return made


def ask(targets: Targets, name: str, **params: Any) -> tuple[str, dict[str, int | str]]:
    probe = library.probe(name)
    verdict = probe.run(targets, probe.parameters({"node": "web", **params}))
    assert verdict.outcome != "error", verdict
    return verdict.outcome, dict(verdict.facts)


def test_an_answer_and_its_body(servers: Servers, targets: Targets) -> None:
    outcome, facts = ask(targets, "http_get", endpoint="ok", status=200)
    assert (outcome, facts["status"], facts["bytes"]) == ("passed", 200, 13)
    for params, wanted in (
        ({"body_equals": "one\nthree  3\n"}, "passed"),
        ({"body_equals": "one"}, "failed"),
        ({"body_contains": "ne\nth"}, "passed"),
        ({"body_matches": "^thre{2} +[0-9]$"}, "passed"),
        ({"body_matches": "^e"}, "failed"),
        ({"body_matches": "-x|one"}, "passed"),
    ):
        assert ask(targets, "http_get", endpoint="ok", status=200, **params)[0] == wanted, params
    # A name that this machine resolves itself leads to the node's address too.
    for host in ("shop.example", "localhost"):
        ask(targets, "http_get", endpoint="ok", status=200, host=host)
    hosts = [host for _, _, host, _ in servers.asked]
    assert hosts == [f"web:{servers.port}"] * 7 + ["shop.example", "localhost"]


def test_a_pattern_that_grep_refuses_is_an_error(targets: Targets) -> None:
    probe = library.probe("http_get")
    asked: dict[str, Any] = {"node": "web", "endpoint": "ok", "status": 200, "body_matches": "a(b"}
    verdict = probe.run(targets, probe.parameters(asked))
    assert (verdict.outcome, verdict.reason) == ("error", "command_failed")


def test_the_ways_in_which_no_answer_comes(targets: Targets) -> None:
    for endpoint, more, error in (
        ("closed", {}, "no_connection"),
        ("slow", {"within_ms": 100}, "no_answer"),
        ("silent", {"within_ms": 200}, "no_answer"),
        ("drop", {}, "broken"),
        ("header", {}, "broken"),
        ("other-protocol", {}, "broken"),
    ):
        outcome, facts = ask(targets, "http_get", endpoint=endpoint, error=error, **more)
        assert (outcome, facts["error"]) == ("passed", error)
        assert ask(targets, "http_get", endpoint=endpoint, status=200, **more)[0] == "failed"
    # With time enough the slow one answers.
    outcome, facts = ask(targets, "http_get", endpoint="slow", status=200)
    assert outcome == "passed" and int(facts["milliseconds"]) >= 500


def test_a_transfer_coding_nobody_knows_is_an_answer_or_a_broken_one(targets: Targets) -> None:
    # curl 8.5 takes the body as it comes, and curl 8.18 refuses it. Both say something of the
    # target, so the probe never ends without a verdict.
    outcome, facts = ask(targets, "http_get", endpoint="coding", status=200)
    del facts["milliseconds"]
    assert (outcome, facts) in (
        ("passed", {"status": 200, "bytes": len("body")}),
        ("failed", {"error": "broken"}),
    )
    # Asked for the break, the probe says of the same answer the opposite.
    opposite = {"passed": "failed", "failed": "passed"}[outcome]
    assert ask(targets, "http_get", endpoint="coding", error="broken")[0] == opposite


@pytest.mark.parametrize(("endpoint", "begun"), [("large", False), ("stream", True)])
def test_a_large_answer_has_a_status_and_no_body(
    targets: Targets, endpoint: str, begun: bool
) -> None:
    outcome, facts = ask(targets, "http_get", endpoint=endpoint, status=200)
    assert (outcome, facts["status"]) == ("passed", 200)
    # Without a length nothing tells how large it is until too much of it has come.
    assert (int(facts["bytes"]) > 0) == begun
    asked = ask(targets, "http_get", endpoint=endpoint, status=200, body_contains="hello")
    assert asked[0] == "failed"


def test_what_is_posted_arrives_as_it_is(targets: Targets) -> None:
    sent = {"endpoint": "upload", "content_type": "text/plain"}
    outcome, facts = ask(targets, "http_post", body="@/etc/hostname", status=200, **sent)
    # The type, a blank and the fourteen characters themselves, and no file's content.
    assert (outcome, facts["bytes"]) == ("passed", len("text/plain @/etc/hostname"))
    assert ask(targets, "http_post", body="b" * 65_536, status=413, **sent)[0] == "passed"


def test_redirects_stay_in_the_run(servers: Servers, targets: Targets) -> None:
    port = servers.port
    chain = {"status": 200, "host": f"shop.example:{port}"}
    outcome, facts = ask(targets, "http_redirect_chain", endpoint="old", first="/new", **chain)
    assert (outcome, facts["redirects"], facts["stopped_by"]) == ("passed", 2, "answer")
    assert servers.asked == [
        ("GET", "web", f"shop.example:{port}", path) for path in ("/old", "/new", "/last")
    ]
    servers.asked.clear()
    outcome, facts = ask(targets, "http_redirect_chain", endpoint="a", cycle=True)
    assert (outcome, facts["redirects"], len(servers.asked)) == ("passed", 2, 2)
    servers.asked.clear()
    outcome, facts = ask(targets, "http_redirect_chain", endpoint="away", status=200)
    assert (outcome, facts["stopped_by"], len(servers.asked)) == ("failed", "target", 1)
    servers.asked.clear()
    outcome, facts = ask(targets, "http_redirect_chain", endpoint="moved", status=301)
    assert (outcome, facts["stopped_by"], len(servers.asked)) == ("failed", "target", 1)
    servers.asked.clear()
    # The alias is another host than the one the step names, also where both lead to the node.
    alias = {"status": 200, "host": f"shop.example:{port}"}
    assert ask(targets, "http_redirect_chain", endpoint="alias", first="/last", **alias)[0] == (
        "failed"
    )
    assert [host for _, _, host, _ in servers.asked] == [f"shop.example:{port}", f"web:{port}"]
    servers.asked.clear()
    # A node's alias leads to that node's own address.
    assert ask(targets, "http_redirect_chain", endpoint="other", status=200)[0] == "passed"
    assert servers.asked == [
        ("GET", "web", f"web:{port}", "/other"),
        ("GET", "db", f"db:{port}", "/there"),
    ]


def test_a_value_makes_the_round_trip(servers: Servers, targets: Targets) -> None:
    trip = {"send": "names", "read": "names", "field": "name"}
    assert ask(targets, "http_roundtrip", **trip)[0] == "passed"
    assert ask(targets, "http_roundtrip", **trip)[0] == "passed"
    assert len(set(servers.names)) == 2
    outcome, facts = ask(targets, "http_roundtrip", **(trip | {"read": "ok"}))
    assert (outcome, facts["stopped_by"]) == ("failed", "value")


def test_a_connection_is_taken_where_something_listens(targets: Targets) -> None:
    assert ask(targets, "tcp_connect", endpoint="ok") == ("passed", {"status": 0})
    assert ask(targets, "tcp_connect", endpoint="closed") == ("failed", {"status": 1})
    assert ask(targets, "tcp_connect", endpoint="closed", open=False)[0] == "passed"
    # Where a connection is neither taken nor refused, nc gives up after its time.
    silent = {"endpoint": "silent", "within_s": 1}
    assert ask(targets, "tcp_connect", **silent) == ("failed", {"status": 1})
