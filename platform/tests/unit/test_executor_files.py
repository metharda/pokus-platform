"""The tool that reads a file: through Incus, on the resolved path, whole and text or not at all."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st
from potka_executor.bundle import bundle_hash
from potka_executor.errors import Failure
from potka_executor.files import READS, Files, is_text
from potka_executor.handlers import HANDLERS, handlers, list_nodes
from potka_executor.patch import PATCHES, Patches
from potka_executor.pipeline import Done, NoPermit, Permit, Recorded
from potka_executor.policy import Decision
from potka_executor.queries import Queries, connected
from potka_executor.sessions import Diagnosed
from potka_incus import client as incus
from potka_testing.contract import Database
from potka_testing.executor import NO_PROXY, Targets, carried, targets
from potka_testing.opa import BUNDLE
from potka_testing.pipelines import Rig, rig, unasked
from potka_testing.registrations import INSTANCES, REGISTRY, RUN, TOKEN
from potka_tools.arguments import Call, check, resolved
from potka_tools.registry import HANDLERS as HANDLED
from potka_tools.registry import Tool

pytestmark = pytest.mark.anyio
RELEASE = bundle_hash(BUNDLE)
WEB = INSTANCES["web"]
SHOWN = 65536
"""The bytes the registry's tool shows of a file."""
OFFERED = ("list_nodes", "get_service_status", "read_file")
CONF = b"events {}\nhttp { server { listen 80; } }\n"
FULL = Diagnosed(label="resource.disk_full", confidence=8 / 9)
NOT_FOUND = {"code": "not_found", "argument": None, "message": "no such file or directory"}
NOT_A_FILE = {"code": "not_a_file", "argument": None, "message": "not a regular file"}
TOO_LARGE = {
    "code": "too_large",
    "argument": None,
    "message": "the file is larger than the tool reads",
}
NOT_TEXT = {"code": "not_text", "argument": None, "message": "the file is not text"}
LINK_OUTSIDE = {
    "code": "link_outside",
    "argument": None,
    "message": "the path leads out of the places the tool may use",
}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@dataclass
class Spy:
    """The Incus client's file call, keeping what it was asked.

    Attributes:
        client: The client that answers.
        asked: Each read: the instance, the path and the most bytes.
        fails: An error every read ends as, when a test sets one.
        looked: The instances that were asked for.
        before: Called before a read is passed on, when a test sets it.
    """

    client: incus.Incus
    asked: list[tuple[str, str, int | None]] = field(default_factory=list)
    fails: BaseException | None = None
    looked: list[str] = field(default_factory=list)
    before: Callable[[], None] | None = None

    def read_file(self, name: str, path: str, *, most: int | None = None) -> incus.File:
        self.asked.append((name, path, most))
        if self.fails is not None:
            raise self.fails
        if self.before is not None:
            self.before()
        return self.client.read_file(name, path, most=most)

    def instance(self, name: str) -> incus.Instance:
        self.looked.append(name)
        return self.client.instance(name)


@pytest.fixture
def lab() -> Iterator[Targets]:
    with targets() as made:
        inside = made.fake.instance("bench", WEB).inside
        inside.mkdir("/etc/nginx/conf.d")
        inside.write("/etc/nginx/nginx.conf", CONF)
        inside.write("/etc/nginx/empty", b"")
        inside.write("/etc/nginx/full", b"a" * SHOWN)
        inside.write("/etc/nginx/over", b"a" * (SHOWN + 1))
        inside.write("/etc/nginx/huge", b"a" * (SHOWN * 3))
        inside.write("/etc/nginx/words", "größe: 3 µs — ok\n".encode())
        inside.write("/etc/nginx/binary", b"\x7fELF\x02\x01\x01\x00")
        inside.write("/etc/nginx/latin", b"gr\xf6\xdfe\n")
        inside.write("/etc/nginx/cut", "größe".encode()[:3])
        inside.mkdir("/srv/webapp/releases/7")
        inside.write("/srv/webapp/releases/7/app.ini", b"[app]\nworkers = 2\n")
        inside.mkdir("/etc/ssl/private")
        inside.write("/etc/ssl/private/server.key", b"key\n")
        inside.link("/etc/nginx/app", "/srv/webapp/releases/7/app.ini")
        inside.link("/etc/nginx/current", "/srv/webapp/releases/7")
        inside.link("/etc/nginx/key", "/etc/ssl/private/server.key")
        inside.link("/etc/nginx/dir", "conf.d")
        yield made


@pytest.fixture
def spy(lab: Targets) -> Spy:
    return Spy(lab.client)


@pytest.fixture
async def made(
    migrated_database: Database, opa_server: str, lab: Targets, spy: Spy
) -> AsyncIterator[Rig]:
    reads = carried(spy, lab.client)
    offered = rig(
        migrated_database,
        opa_server,
        handlers=reads,
        commands=lab.runner(),
        tools=list(OFFERED),
        evidence_tools=["list_nodes"],
    )
    async with offered as ready:
        ready.sessions.diagnosed(RUN, FULL)
        yield ready


def of(name: str) -> Tool:
    found = REGISTRY.tool(name)
    assert found is not None
    return found


def ran(lab: Targets) -> list[tuple[str, ...]]:
    return [execution.argv[3:] for execution in lab.ran()]


def failures(made: Rig) -> list[str]:
    return [str(e.data["failure"]) for e in made.fake.taken if e.type == "potka.exec.failure"]


async def read(made: Rig, path: str) -> Any:
    return await made.agent("read_file", {"node": "web", "path": path})


# What is text.


@pytest.mark.parametrize(
    ("content", "text"),
    [
        (b"", True),
        (b"a\n", True),
        (b"\t\r\n\x1b[0m", True),
        ("größe — µ 文字 🙂".encode(), True),
        (b"\xef\xbb\xbfwith a mark\n", True),
        (b"a\x00b", False),
        (b"\x00", False),
        (b"gr\xf6\xdfe", False),
        (b"\xff\xfe a", False),
        ("größe".encode()[:3], False),
        (b"\xed\xa0\x80", False),
        (b"\xc0\xaf", False),
    ],
)
def test_text_is_utf_8_without_a_nul(content: bytes, text: bool) -> None:
    assert is_text(content) is text


@given(st.text())
def test_any_text_without_a_nul_is_text_and_none_with_one(text: str) -> None:
    content = text.encode("utf-8", errors="ignore")
    assert is_text(content) is ("\x00" not in text)


def test_the_handlers_of_an_executor_with_targets_are_its_tools_own_and_cannot_be_changed(
    lab: Targets,
) -> None:
    async def keep(content: bytes) -> str:
        return hashlib.sha256(content).hexdigest()

    files = Files(lab.client)
    patches = Patches(lab.client, keep, validator_timeout_s=30)
    queries = Queries(connected(NO_PROXY, 1), timeout_s=1)
    with_files = handlers(files, patches, queries)
    assert sorted(with_files) == [
        "apply_config_patch",
        "list_nodes",
        "query_logs",
        "query_metrics",
        "read_file",
    ]
    assert (with_files["query_logs"], with_files["query_metrics"]) == (
        queries.logs,
        queries.metrics,
    )
    # Every handler the registry's tools name is one of them, and no other is.
    assert set(with_files) == set(HANDLED) == {tool.handler for tool in REGISTRY.tools} - {None}
    assert (READS, PATCHES) == ("read_file", "apply_config_patch")
    assert with_files["list_nodes"] is list_nodes and with_files["read_file"] == files.read
    assert with_files["apply_config_patch"] == patches.patch
    assert sorted(HANDLERS) == ["list_nodes"]
    with pytest.raises(TypeError):
        with_files["http_probe"] = list_nodes  # type: ignore[index]
    # The registry's tool is one the handler reads for: one path, a number of bytes shown.
    assert (of("read_file").handler, of("read_file").max_output_bytes) == ("read_file", SHOWN)


# The tool, through the pipeline, on a target's files.


async def test_a_text_file_is_read_whole_through_incus_and_recorded_as_a_handler_s_work(
    made: Rig, lab: Targets, spy: Spy
) -> None:
    result = await read(made, "/etc/nginx/nginx.conf")
    assert (result.status, result.error, result.exit_code) == ("ok", None, None)
    assert (result.stdout, result.stderr, result.truncated) == (CONF.decode(), "", False)
    # One byte more than the tool shows is asked for, of the call's instance, and no more.
    assert spy.asked == [(WEB, "/etc/nginx/nginx.conf", SHOWN + 1)]
    # The node resolved the path first; the read is no command.
    assert ran(lab) == [("realpath", "-e", "--", "/etc/nginx/nginx.conf")]
    (call,) = made.rows("tool_calls")
    resolved_row, read_row = made.rows("executions")
    assert resolved_row["argv"][3] == "realpath" and read_row["tool_call_id"] == call["id"]
    assert (read_row["argv"], read_row["status"], read_row["exit_code"]) == ([], "ok", None)
    assert (read_row["node_alias"], read_row["instance_name"]) == ("web", WEB)
    assert made.fake.artifacts[read_row["stdout_artifact"]] == CONF
    assert read_row["stdout_artifact"] == hashlib.sha256(CONF).hexdigest()
    assert read_row["truncated"] is False
    assert made.run.unusable is False and failures(made) == []


async def test_the_file_that_is_read_is_the_one_the_node_resolved(
    made: Rig, lab: Targets, spy: Spy
) -> None:
    # A link to a file, and a link on the way, both into a place the tool may read.
    for asked in ("/etc/nginx/app", "/etc/nginx/current/app.ini"):
        result = await read(made, asked)
        assert (result.status, result.stdout) == ("ok", "[app]\nworkers = 2\n")
    assert spy.asked == [(WEB, "/srv/webapp/releases/7/app.ini", SHOWN + 1)] * 2
    # What was asked is what is recorded of the call.
    assert [row["args"]["path"] for row in made.rows("tool_calls")] == [
        "/etc/nginx/app",
        "/etc/nginx/current/app.ini",
    ]
    # A link that leads out of the tool's places: nothing is read.
    out = await read(made, "/etc/nginx/key")
    assert out.error is not None and out.error.model_dump() == LINK_OUTSIDE
    assert (out.stdout, len(spy.asked)) == ("", 2)


@pytest.mark.parametrize(
    ("path", "content"),
    [
        ("/etc/nginx/empty", b""),
        ("/etc/nginx/full", b"a" * SHOWN),
        ("/etc/nginx/words", "größe: 3 µs — ok\n".encode()),
    ],
)
async def test_an_empty_file_a_file_of_all_the_bytes_shown_and_text_beyond_ascii_are_read(
    made: Rig, path: str, content: bytes
) -> None:
    result = await read(made, path)
    assert (result.status, result.truncated) == ("ok", False)
    assert result.stdout == content.decode()
    (_, row) = made.rows("executions")
    assert made.fake.artifacts[row["stdout_artifact"]] == content


@pytest.mark.parametrize(
    ("path", "word"),
    [
        ("/etc/nginx/over", TOO_LARGE),
        ("/etc/nginx/huge", TOO_LARGE),
        ("/etc/nginx/binary", NOT_TEXT),
        ("/etc/nginx/latin", NOT_TEXT),
        ("/etc/nginx/cut", NOT_TEXT),
        ("/etc/nginx/conf.d", NOT_A_FILE),
        ("/etc/nginx/dir", NOT_A_FILE),
        ("/etc/nginx", NOT_A_FILE),
    ],
)
async def test_what_is_no_text_file_of_the_size_shown_is_the_model_s_error_with_nothing_of_it(
    made: Rig, spy: Spy, path: str, word: dict[str, Any]
) -> None:
    result = await read(made, path)
    assert result.error is not None and result.error.model_dump() == word
    assert (result.status, result.stdout, result.stderr, result.exit_code) == (
        "error",
        "",
        "",
        None,
    )
    # It was read, to one byte more than is shown at most, and nothing of it is kept.
    assert [most for _, _, most in spy.asked] == [SHOWN + 1]
    (_, row) = made.rows("executions")
    empty = hashlib.sha256(b"").hexdigest()
    assert (row["argv"], row["status"]) == ([], "error")
    assert (row["stdout_artifact"], row["stderr_artifact"]) == (empty, empty)
    assert made.run.unusable is False and failures(made) == []


@pytest.mark.parametrize(
    ("fails", "word"),
    [
        (incus.NotFound("gone", 404), NOT_FOUND),
        (incus.WrongKind("a symlink, not a file", "symlink"), NOT_A_FILE),
        (incus.WrongKind("a directory, not a file", "directory"), NOT_A_FILE),
    ],
)
async def test_a_file_that_changed_after_its_path_was_resolved_is_the_model_s_error(
    made: Rig, spy: Spy, fails: BaseException, word: dict[str, Any]
) -> None:
    spy.fails = fails
    result = await read(made, "/etc/nginx/nginx.conf")
    assert result.error is not None and result.error.model_dump() == word
    assert (result.status, result.stdout) == ("error", "")
    assert made.run.unusable is False and failures(made) == []
    # "Not found" is the file's only of an instance that is there: it was asked for.
    assert spy.looked == ([WEB] if word == NOT_FOUND else [])


async def test_a_file_removed_in_a_target_after_its_path_was_resolved_is_not_found(
    made: Rig, lab: Targets, spy: Spy
) -> None:
    inside = lab.fake.instance("bench", WEB).inside
    spy.before = lambda: inside.delete("/etc/nginx/nginx.conf")
    result = await read(made, "/etc/nginx/nginx.conf")
    assert result.error is not None and result.error.model_dump() == NOT_FOUND
    assert spy.looked == [WEB] and failures(made) == []


async def test_an_instance_that_is_gone_is_incus_s_failure_and_not_a_file_that_is_not_there(
    made: Rig, lab: Targets, spy: Spy
) -> None:
    def gone() -> None:
        lab.client.stop(WEB, force=True)
        lab.client.delete(WEB)

    spy.before = gone
    with pytest.raises(Failure) as raised:
        await asyncio.wait_for(read(made, "/etc/nginx/nginx.conf"), 20)
    assert (raised.value.failure, raised.value.status) == ("incus_unavailable", 503)
    # Incus said "not found" to the read and to the question after it.
    assert (len(spy.asked), spy.looked) == (1, [WEB])
    (_, row) = made.rows("executions")
    assert (row["argv"], row["status"]) == ([], "incus_unavailable")
    assert made.run.unusable is False and failures(made) == ["incus_unavailable"]


@pytest.mark.parametrize(
    ("fails", "word", "closed"),
    [
        (incus.Unreachable("S3cret no answer"), "incus_unavailable", False),
        (
            incus.IncusError("S3cret t-4f9a1c: a file without its owner and mode", 200),
            "incus_unavailable",
            False,
        ),
        (incus.Forbidden("S3cret", 403), "incus_unavailable", False),
        (incus.WrongKind("S3cret a thing of no kind", ""), "incus_unavailable", False),
        (ValueError("S3cret not a path"), "target_unusable", True),
        (RuntimeError("S3cret"), "target_unusable", True),
    ],
)
async def test_a_read_that_incus_does_not_answer_is_a_failure_and_never_a_result(
    made: Rig, spy: Spy, fails: BaseException, word: str, closed: bool
) -> None:
    spy.fails = fails
    with pytest.raises(Failure) as raised:
        await asyncio.wait_for(read(made, "/etc/nginx/nginx.conf"), 20)
    assert (raised.value.failure, raised.value.status) == (word, 503)
    (_, row) = made.rows("executions")
    assert (row["argv"], row["status"], row["exit_code"]) == ([], word, None)
    assert made.run.unusable is closed and failures(made) == [word]
    assert "S3cret" not in str(made.rows("executions")) + str(made.fake.taken)


async def test_a_path_that_is_not_there_is_not_read(made: Rig, spy: Spy) -> None:
    result = await read(made, "/etc/nginx/missing.conf")
    assert result.error is not None and result.error.model_dump() == NOT_FOUND
    behind = await read(made, "/etc/nginx/key/x")
    assert behind.error is not None and behind.error.model_dump() == LINK_OUTSIDE
    assert spy.asked == []


# The handler's own guards.


def permit_for(made: Rig, admitted: Any, name: str, args: dict[str, str]) -> Permit:
    call = check(of(name), args, admitted.run.context)
    allowed = Decision(effect="allow", rule_id="read_only", reason="read_only", bundle_hash=RELEASE)
    return Permit(admitted, Recorded(1, allowed, call), None, RELEASE)


async def test_nothing_is_read_without_a_used_permit_for_the_call_or_on_a_path_no_rule_passes(
    made: Rig, spy: Spy
) -> None:
    files = Files(spy)
    with made.sessions.call("agent", TOKEN, "call-1") as admitted:
        context = admitted.run.context
        permit = permit_for(made, admitted, "read_file", {"node": "web", "path": "/etc/nginx/app"})
        asked = permit.call
        with pytest.raises(NoPermit, match=r"^not_allowed$"):
            await files.read(permit, asked, unasked)
        permit.use()
        # Another call than the permit's, though one the tool could be given.
        other = check(of("read_file"), {"node": "web", "path": "/etc/nginx/nginx.conf"}, context)
        elsewhere = Call(asked.tool, "db", asked.args, asked.values)
        for call in (other, elsewhere):
            with pytest.raises(NoPermit, match=r"^not_allowed$"):
                await files.read(permit, call, unasked)
        # The permit's call with a path the rule does not pass.
        for path in ("/etc/ssl/private/server.key", "/etc/shadow", "/proc/1/environ", "/", ""):
            with pytest.raises(NoPermit, match=r"^not_allowed$"):
                other = Call(asked.tool, asked.node, asked.args, {"path": path})
                await files.read(permit, other, unasked)
        assert spy.asked == []
        # The permit's call with the path its node resolved: read from the call it is given.
        acting = resolved(asked, context, "path", "/srv/webapp/releases/7/app.ini")
        done = await files.read(permit, acting, unasked)
        assert (done.status, done.stdout.kept) == ("ok", b"[app]\nworkers = 2\n")
        assert spy.asked == [(WEB, "/srv/webapp/releases/7/app.ini", SHOWN + 1)]
    with made.sessions.call("agent", TOKEN, "call-2") as admitted:
        # Under a permit for another tool nothing is read, whatever the tool's path.
        listing = permit_for(made, admitted, "list_dir", {"node": "web", "path": "/etc/nginx"})
        listing.use()
        with pytest.raises(NoPermit, match=r"^not_allowed$"):
            await files.read(listing, listing.call, unasked)
        nodes = permit_for(made, admitted, "list_nodes", {})
        with pytest.raises(NoPermit, match=r"^not_allowed$"):
            await files.read(nodes, nodes.call, unasked)
        assert len(spy.asked) == 1


@pytest.mark.parametrize("shape", ["two paths", "no number of bytes shown", "another handler"])
async def test_a_tool_of_another_shape_is_not_read_for(made: Rig, spy: Spy, shape: str) -> None:
    # No registry holds such a tool: a handler's arguments are its own. Made past that check.
    files = Files(spy)
    reads = of("read_file")
    given = {"node": "web", "path": "/etc/nginx/nginx.conf"}
    if shape == "two paths":
        odd = reads.model_copy(update={"args": {**reads.args, "other": reads.args["path"]}})
        given["other"] = "/etc/nginx/nginx.conf"
    elif shape == "another handler":
        odd = reads.model_copy(update={"handler": "list_nodes"})
    else:
        odd = reads.model_copy(update={"max_output_bytes": None})
    with made.sessions.call("agent", TOKEN, "call-1") as admitted:
        call = check(odd, given, admitted.run.context)
        allowed = Decision(
            effect="allow", rule_id="read_only", reason="read_only", bundle_hash=RELEASE
        )
        permit = Permit(admitted, Recorded(1, allowed, call), None, RELEASE)
        permit.use()
        with pytest.raises(NoPermit, match=r"^not_allowed$"):
            await files.read(permit, call, unasked)
    assert spy.asked == []


async def test_the_failure_of_a_read_carries_nothing_of_the_client_s_error(
    made: Rig, spy: Spy
) -> None:
    files = Files(spy)
    spy.fails = incus.IncusError(f"the instance {WEB} did not answer", 500)
    with made.sessions.call("agent", TOKEN, "call-1") as admitted:
        permit = permit_for(made, admitted, "read_file", {"node": "web", "path": "/etc/nginx/app"})
        permit.use()
        with pytest.raises(Failure) as raised:
            await files.read(permit, permit.call, unasked)
    failure = raised.value
    assert (failure.failure, failure.status) == ("incus_unavailable", 503)
    assert failure.__cause__ is None and failure.__context__ is None
    assert WEB not in str(failure) + repr(failure.args)


async def test_a_handler_s_end_is_an_output_or_one_of_its_words(made: Rig, lab: Targets) -> None:
    files = Files(lab.client)
    with made.sessions.call("agent", TOKEN, "call-1") as admitted:
        permit = permit_for(made, admitted, "read_file", {"node": "web", "path": "/etc/nginx/over"})
        permit.use()
        done = await files.read(permit, permit.call, unasked)
    assert done == Done(status="error", error="too_large")
