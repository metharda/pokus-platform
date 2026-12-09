"""A path in a target: resolved by the call's node, held to the rule, and only then acted on."""

from __future__ import annotations

import asyncio
import hashlib
import posixpath
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from potka_executor import paths
from potka_executor.bundle import bundle_hash
from potka_executor.errors import Failure
from potka_executor.handlers import HANDLERS
from potka_executor.outputs import EMPTY, Stream
from potka_executor.pipeline import Ask, Done, Helper, Known, NoPermit, Permit, Recorded
from potka_executor.policy import Decision
from potka_executor.sessions import Diagnosed
from potka_incus.environment import ENVIRONMENT
from potka_incus.inside import Ended, Inside
from potka_testing import outputs
from potka_testing.contract import Database
from potka_testing.executor import Targets, targets
from potka_testing.opa import BUNDLE
from potka_testing.pipelines import Rig, rig
from potka_testing.registrations import INSTANCES, PROBE_CLIENT, REGISTRY, RUN, TOKEN
from potka_testing.tool_context import context
from potka_testing.tools import handler, http_probe, remove_file, restart_service, tool
from potka_tools.arguments import Call, check, resolved
from potka_tools.registry import PATH_MAX, Tool

pytestmark = pytest.mark.anyio
RELEASE = bundle_hash(BUNDLE)
CONTEXT = context()
WEB = INSTANCES["web"]
CHECK = ("timeout", "--kill-after=5s", "10s", "realpath", "-e", "--")
LIST = ("timeout", "--kill-after=5s", "15s", "ls", "-l", "--all", "--time-style=long-iso", "--")
OFFERED = ("list_nodes", "get_service_status", "list_dir", "remove_file", "read_file")
EVIDENCE = ["list_nodes"]
META = {"rationale": "the disk is full", "expected_effect": "room", "action_confidence": 7}
FULL = Diagnosed(label="resource.disk_full", confidence=8 / 9)
EMPTY_SHA = hashlib.sha256(b"").hexdigest()
ROOTS = ("/tmp", "/var/tmp", "/var/cache")  # noqa: S108
ACTED: list[tuple[Permit, Call]] = []
"""What the tests' handler of ``read_file`` was started with."""


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def read(permit: Permit, call: Call, ask: Ask) -> Done:
    ACTED.append((permit, call))
    return Done(status="ok", stdout=Stream.whole(b"server {}\n"))


@pytest.fixture
async def made(migrated_database: Database, opa_server: str) -> AsyncIterator[Rig]:
    ACTED.clear()
    handlers = {**HANDLERS, "read_file": read}
    offered = rig(
        migrated_database,
        opa_server,
        handlers=handlers,
        tools=list(OFFERED),
        evidence_tools=EVIDENCE,
    )
    async with offered as ready:
        ready.sessions.diagnosed(RUN, FULL)
        yield ready


def of(name: str) -> Tool:
    found = REGISTRY.tool(name)
    assert found is not None
    return found


def answers(path: bytes) -> Done:
    """The check's end with PATH as its answer."""
    return Done(status="ok", exit_code=0, stdout=Stream.whole(path + b"\n"))


async def fails(word: str, call: Any) -> None:
    with pytest.raises(Failure) as raised:
        await asyncio.wait_for(call, 20)
    assert (raised.value.failure, raised.value.status) == (word, 503)
    assert raised.value.__cause__ is None and raised.value.__context__ is None


def failures(made: Rig) -> list[str]:
    return [str(e.data["failure"]) for e in made.fake.taken if e.type == "potka.exec.failure"]


def calls(made: Rig) -> list[dict[str, Any]]:
    return [dict(e.data) for e in made.fake.taken if e.type == "potka.exec.tool-call"]


# Which tools have a path, and what is asked of the node.


def test_every_tool_of_the_registry_that_has_a_path_is_one_whose_path_is_resolved() -> None:
    with_a_path = sorted(
        t.name for t in REGISTRY.tools if any(a.type == "path" for a in t.args.values())
    )
    assert with_a_path == sorted(paths.RESOLVES)
    assert all(paths.known(found) for found in REGISTRY.tools)
    assert paths.RESOLVES == {
        "read_file": "whole",
        "list_dir": "whole",
        "apply_config_patch": "whole",
        "remove_file": "directory",
    }
    with pytest.raises(TypeError):
        paths.RESOLVES["chmod_file"] = "whole"  # type: ignore[index]


def test_a_tool_with_a_path_that_nobody_resolves_is_not_known() -> None:
    entry = remove_file()
    assert paths.known(tool(entry)) and paths.known(tool(restart_service()))
    # Another name: nothing says what of its path is resolved.
    assert not paths.known(tool({**entry, "name": "chmod_file"}))
    # Two paths: one check resolves one.
    two = {**entry, "args": {**entry["args"], "other": dict(entry["args"]["path"])}}
    two["exec"] = {**entry["exec"], "argv": ["rm", "--", "{path}", "{other}"]}
    assert not paths.known(tool(two))
    # On the probe client: the path would be resolved where the tool does not act.
    assert not paths.known(tool({**entry, "exec": {**entry["exec"], "on": "probe_client"}}))
    assert paths.known(tool(http_probe())) and paths.known(tool(handler("list_nodes")))
    assert paths.known(tool(handler("read_file")))
    assert not paths.known(tool({**handler("read_file"), "name": "read_any"}))


def test_the_node_is_asked_for_the_whole_path_or_for_the_directory_of_a_name_to_remove() -> None:
    listed = check(of("list_dir"), {"node": "web", "path": "/etc/nginx/conf.d"}, CONTEXT)
    assert paths.question(listed) == paths.Question("path", "/etc/nginx/conf.d", None)
    gone = check(of("remove_file"), {"node": "web", "path": "/var/cache/app/old.tmp"}, CONTEXT)
    assert paths.question(gone) == paths.Question("path", "/var/cache/app", "old.tmp")
    top = check(of("remove_file"), {"node": "web", "path": "/var/cache/old.tmp"}, CONTEXT)
    assert paths.question(top) == paths.Question("path", "/var/cache", "old.tmp")
    status = check(of("get_service_status"), {"node": "web", "unit": "nginx.service"}, CONTEXT)
    assert paths.question(status) is None
    assert paths.question(check(of("list_nodes"), {}, CONTEXT)) is None
    unknown = tool({**remove_file(), "name": "chmod_file"})
    with pytest.raises(ValueError, match=r"^a tool with a path that is not resolved is not"):
        paths.question(check(unknown, {"node": "web", "path": "/var/cache/a"}, CONTEXT))
    assert (paths.PROGRAM, paths.TIMEOUT_S, paths.KILL_AFTER_S) == (("realpath", "-e", "--"), 10, 5)


@pytest.mark.parametrize(
    ("stdout", "path"),
    [
        (b"/etc/nginx\n", "/etc/nginx"),
        (b"/\n", "/"),
        (b"/srv/a b\n", "/srv/a b"),
        # A name with a line feed, and one that is no text: an answer, which no rule passes.
        (b"/srv/a\nb\n", "/srv/a\nb"),
        (b"/srv/a\n\n", "/srv/a\n"),
        (b"/srv/\xff\n", "/srv/\udcff"),
        # No answer of the program's.
        (b"", None),
        (b"\n", None),
        (b"/etc/nginx", None),
        (b"etc/nginx\n", None),
        (b" /etc/nginx\n", None),
        (b"/etc/\x00nginx\n", None),
        (b"/etc/nginx\r", None),
    ],
)
def test_an_answer_is_one_absolute_line_and_nothing_else(stdout: bytes, path: str | None) -> None:
    assert paths.answer(stdout) == path


def test_the_answer_is_held_to_the_rule_with_the_last_name_as_it_was_asked() -> None:
    listed = check(of("list_dir"), {"node": "web", "path": "/etc/nginx/current"}, CONTEXT)
    asked = paths.question(listed)
    assert asked is not None
    acting = paths.settled(listed, CONTEXT, asked, "/srv/webapp/releases/7")
    assert acting is not None and acting.values["path"] == "/srv/webapp/releases/7"
    assert acting.args == listed.args and listed.values["path"] == "/etc/nginx/current"
    for outside in ("/etc/shadow", "/proc/1", "/", "/srv/webapp/a\nb", "/srv/webapp/\udcff", ""):
        assert paths.settled(listed, CONTEXT, asked, outside) is None
    gone = check(of("remove_file"), {"node": "web", "path": "/var/cache/app/old.tmp"}, CONTEXT)
    asked = paths.question(gone)
    assert asked is not None
    for directory, path in (
        ("/var/cache/app", "/var/cache/app/old.tmp"),
        ("/var/tmp/releases/7", "/var/tmp/releases/7/old.tmp"),  # noqa: S108
        # A root itself may be the directory: the name in it lies below the root.
        ("/var/cache", "/var/cache/old.tmp"),
    ):
        acting = paths.settled(gone, CONTEXT, asked, directory)
        assert acting is not None and acting.values["path"] == path
    for outside in ("/etc", "/", "/var", "/var/cache2", "/proc/1/cwd", "/var/cache/a\nb"):
        assert paths.settled(gone, CONTEXT, asked, outside) is None


def test_a_call_is_a_permit_s_own_as_it_is_or_with_a_path_the_rule_passes() -> None:
    listed = check(of("list_dir"), {"node": "web", "path": "/etc/nginx/current"}, CONTEXT)
    assert paths.its_own(listed, listed, CONTEXT)
    assert paths.its_own(resolved(listed, CONTEXT, "path", "/srv/webapp/a"), listed, CONTEXT)
    other = check(of("list_dir"), {"node": "web", "path": "/etc/nginx/other"}, CONTEXT)
    # Another call, though its path passes the rule: what was asked is part of the call.
    assert not paths.its_own(other, listed, CONTEXT)
    assert not paths.its_own(resolved(other, CONTEXT, "path", "/srv/webapp/a"), listed, CONTEXT)
    # A path the rule does not pass, in a call made by hand.
    for path in ("/etc/shadow", "/proc/1/environ", "/etc/nginx/../shadow", "", "/srv/webapp/a\n"):
        made = Call(listed.tool, listed.node, listed.args, {"path": path})
        assert not paths.its_own(made, listed, CONTEXT)
    # Another node, another tool, a value more or less.
    there = Call(listed.tool, "db", listed.args, listed.values)
    assert not paths.its_own(there, listed, CONTEXT)
    read = check(of("read_file"), {"node": "web", "path": "/etc/nginx/current"}, CONTEXT)
    assert not paths.its_own(read, listed, CONTEXT)
    assert not paths.its_own(Call(listed.tool, "web", listed.args, {}), listed, CONTEXT)
    more = Call(listed.tool, "web", listed.args, {**listed.values, "unit": "x"})
    assert not paths.its_own(more, listed, CONTEXT)
    # A tool without a path has one form.
    status = check(of("get_service_status"), {"node": "web", "unit": "nginx.service"}, CONTEXT)
    moved = Call(status.tool, "web", status.args, {"unit": "webapp.service"})
    assert paths.its_own(status, status, CONTEXT) and not paths.its_own(moved, status, CONTEXT)


# The pipeline: the check first, under the call's permit, with a row of its own.


async def test_a_tool_with_a_path_acts_on_what_its_node_resolved_and_the_check_has_its_row(
    made: Rig,
) -> None:
    made.runner.resolves = answers(b"/srv/webapp/releases/7")
    result = await made.agent("list_dir", {"node": "web", "path": "/etc/nginx/current"})
    assert (result.status, result.error, result.stdout) == ("ok", None, "active\n")
    ((helper, where),) = made.runner.helped
    assert helper == Helper(("realpath", "-e", "--", "/etc/nginx/current"), 10, 5, 16640)
    assert helper.argv == (*CHECK, "/etc/nginx/current") and where == WEB
    ((command, instance),) = made.runner.started
    assert command.argv == (*LIST, "/srv/webapp/releases/7") and instance == WEB
    (acting,) = made.runner.acted
    assert acting.args["path"] == "/etc/nginx/current"
    # Two rows of the one call, in the order of what was started.
    (call,) = made.rows("tool_calls")
    first, second = made.rows("executions")
    assert first["tool_call_id"] == second["tool_call_id"] == call["id"]
    assert (first["argv"], first["status"], first["exit_code"]) == (list(helper.argv), "ok", 0)
    assert (first["node_alias"], first["instance_name"]) == ("web", WEB)
    assert made.fake.artifacts[first["stdout_artifact"]] == b"/srv/webapp/releases/7\n"
    assert (first["stderr_artifact"], first["truncated"], first["post_check"]) == (
        EMPTY_SHA,
        False,
        None,
    )
    assert (second["argv"], second["status"]) == (list(command.argv), "ok")
    # What was asked and decided is what is recorded of the call: the path as it was given.
    assert call["args"] == {"node": "web", "path": "/etc/nginx/current"}
    (event,) = calls(made)
    assert (event["status"], event["stdout"]["size"]) == ("ok", len(b"active\n"))
    assert made.run.unusable is False and failures(made) == []


@pytest.mark.parametrize(
    "answer",
    [
        b"/etc/shadow",
        b"/etc/nginx2/nginx.conf",
        b"/etc",
        b"/",
        b"/proc/1/environ",
        b"/dev/sda",
        b"/sys/kernel",
        b"/srv/webapp/a\nb",
        b"/srv/webapp/\xff",
        b"/srv/webapp/" + b"x" * 5000,
    ],
)
async def test_a_path_that_leads_out_of_the_tool_s_places_is_the_model_s_error_and_nothing_acts(
    made: Rig, answer: bytes
) -> None:
    made.runner.resolves = answers(answer)
    result = await made.agent("list_dir", {"node": "web", "path": "/etc/nginx/current"})
    assert (result.status, result.exit_code, result.stdout, result.stderr) == (
        "error",
        None,
        "",
        "",
    )
    assert result.error is not None and result.error.model_dump() == {
        "code": "link_outside",
        "argument": None,
        "message": "the path leads out of the places the tool may use",
    }
    assert result.truncated is False and result.post_check is None
    # Both questions were asked, each with its row and what it answered; nothing of the
    # tool was started.
    assert [helper.program[1] for helper, _ in made.runner.helped] == ["-e", "-m"]
    assert made.runner.started == []
    for row, option in zip(made.rows("executions"), ("-e", "-m"), strict=True):
        assert (row["argv"][3:6], row["status"]) == (["realpath", option, "--"], "ok")
        assert made.fake.artifacts[row["stdout_artifact"]] == answer + b"\n"
    (event,) = calls(made)
    assert (event["status"], event["stdout"]["size"], event["stderr"]["size"]) == ("error", 0, 0)
    # A model's error: the run goes on.
    assert made.run.unusable is False and failures(made) == []
    made.runner.resolves = None
    again = await made.agent("list_dir", {"node": "web", "path": "/etc/nginx"})
    assert again.status == "ok" and made.runner.started[0][0].argv == (*LIST, "/etc/nginx")


def told(result: Any) -> dict[str, Any]:
    """A call's result but for the time it took."""
    return {**result.model_dump(), "duration_ms": 0}


def cannot(path: str, why: str = "No such file or directory") -> Done:
    """The check's end when the program says that it cannot resolve PATH."""
    said = f"realpath: {path}: {why}\n".encode()
    return Done(status="error", exit_code=1, stderr=Stream.whole(said))


NOT_FOUND = {"code": "not_found", "argument": None, "message": "no such file or directory"}
LINK_OUTSIDE = {
    "code": "link_outside",
    "argument": None,
    "message": "the path leads out of the places the tool may use",
}


@pytest.mark.parametrize(
    "why", ["No such file or directory", "Not a directory", "Too many levels of symbolic links"]
)
async def test_a_path_that_is_not_there_is_the_model_s_error_and_says_nothing_of_the_target(
    made: Rig, why: str
) -> None:
    made.runner.resolves = cannot("/etc/nginx/current", why)
    result = await made.agent("list_dir", {"node": "web", "path": "/etc/nginx/current"})
    assert (result.status, result.exit_code, result.stdout, result.stderr) == (
        "error",
        None,
        "",
        "",
    )
    assert result.error is not None and result.error.model_dump() == NOT_FOUND
    # Two questions were asked of the node, and nothing of the tool was started.
    first, second = made.runner.helped
    assert first == (Helper(("realpath", "-e", "--", "/etc/nginx/current"), 10, 5, 16640), WEB)
    assert second == (Helper(("realpath", "-m", "--", "/etc/nginx/current"), 10, 5, 16640), WEB)
    assert made.runner.started == []
    resolved, would = made.rows("executions")
    assert (resolved["argv"][3:5], resolved["status"], resolved["exit_code"]) == (
        ["realpath", "-e"],
        "error",
        1,
    )
    assert made.fake.artifacts[resolved["stderr_artifact"]] == made.runner.resolves.stderr.kept
    assert (would["argv"][3:5], would["status"], would["exit_code"]) == (
        ["realpath", "-m"],
        "ok",
        0,
    )
    assert made.fake.artifacts[would["stdout_artifact"]] == b"/etc/nginx/current\n"
    assert resolved["tool_call_id"] == would["tool_call_id"]
    assert made.run.unusable is False and failures(made) == []


@pytest.mark.parametrize(
    ("would", "word"),
    [
        # Where it would lead is one of the tool's places: it is not there.
        (b"/etc/nginx/current", NOT_FOUND),
        (b"/srv/webapp/releases/8", NOT_FOUND),
        # It would lead out of them: the model is told that, and not whether the name exists.
        (b"/etc/ssl/private/server.key", LINK_OUTSIDE),
        (b"/etc/nginx2", LINK_OUTSIDE),
        (b"/", LINK_OUTSIDE),
        (b"/proc/1/environ", LINK_OUTSIDE),
        (b"/srv/webapp/a\nb", LINK_OUTSIDE),
        (b"/srv/webapp/\xff", LINK_OUTSIDE),
    ],
)
async def test_a_path_that_is_not_there_is_told_as_the_place_it_would_lead_to_is_told(
    made: Rig, would: bytes, word: dict[str, Any]
) -> None:
    made.runner.resolves = cannot("/etc/nginx/current/name")
    made.runner.would = answers(would)
    missing = await made.agent("list_dir", {"node": "web", "path": "/etc/nginx/current/name"})
    assert missing.error is not None and missing.error.model_dump() == word
    assert made.runner.started == [] and len(made.rows("executions")) == 2
    # The same name, there: the model's result is the same when it leads out.
    made.runner.resolves = answers(would)
    there = await made.agent("list_dir", {"node": "web", "path": "/etc/nginx/current/name"})
    if word is LINK_OUTSIDE:
        assert told(there) == told(missing) and made.runner.started == []
        assert len(made.rows("executions")) == 4
    else:
        assert there.status == "ok" and len(made.runner.started) == 1
    assert made.run.unusable is False and failures(made) == []


@pytest.mark.parametrize(
    ("ended", "status"),
    [
        (
            Done(
                status="error", exit_code=1, stderr=Stream.whole(b"realpath: /a: Not a directory\n")
            ),
            1,
        ),
        (Done(status="error", exit_code=2), 2),
        (Done(status="ok", exit_code=0), 0),
        (Done(status="ok", exit_code=0, stdout=Stream.whole(b"etc/nginx\n")), 0),
        (Done(status="ok", exit_code=0, stdout=Stream(b"/etc/nginx\n", 9000)), 0),
        (Known("target_unusable", exit_code=124, outputs=(EMPTY, EMPTY)), 124),
    ],
)
async def test_a_second_question_without_an_answer_closes_the_run(
    made: Rig, ended: Any, status: int
) -> None:
    made.runner.resolves = cannot("/etc/nginx/current")
    made.runner.would = ended
    await fails(
        "target_unusable", made.agent("list_dir", {"node": "web", "path": "/etc/nginx/current"})
    )
    assert made.runner.started == [] and made.run.unusable is True
    first, second = made.rows("executions")
    assert (first["status"], first["exit_code"]) == ("error", 1)
    assert (second["argv"][3:5], second["status"], second["exit_code"]) == (
        ["realpath", "-m"],
        "target_unusable",
        status,
    )
    assert failures(made) == ["target_unusable"] and calls(made) == []


USAGE = outputs.output("realpath-invalid-option")
"""What the real program says of an option it does not have: status 1, two lines."""
QUOTED = outputs.output("realpath-quoted")
"""What it says of a name with a space that is not there: the name in quotes."""
QUOTED_LONG = outputs.output("realpath-quoted-long")
"""What it says of a long name of quotes that is not there: each quote in four bytes."""


def test_the_program_s_words_for_the_longest_path_a_call_names_are_kept_whole() -> None:
    # Each ' of a path is written '\'' in the line of errors: four bytes.
    longest = len(b"realpath: ''") + 4 * PATH_MAX + len(b": ") + max(map(len, paths.CANNOT)) + 1
    assert longest <= paths.KEEP
    ended = QUOTED_LONG.ended()
    assert 2 * PATH_MAX < len(ended.stderr) <= paths.KEEP
    assert paths.cannot(ended.stdout, ended.stderr)


def test_the_program_s_own_words_for_what_it_cannot_resolve_are_read_and_no_other() -> None:
    for name in outputs.names():
        kept = outputs.output(name)
        if not name.startswith("realpath-") or kept.status != 1:
            continue
        ended = kept.ended()
        # Every kept answer with status 1 but the one of the option it does not have.
        assert paths.cannot(ended.stdout, ended.stderr) is (name != USAGE.name), name
    assert (USAGE.status, QUOTED.status) == (1, 1) and paths.cannot(b"", QUOTED.content)
    said = b"realpath: /etc/nginx/a: No such file or directory\n"
    assert paths.cannot(b"", said)
    for stdout, stderr in (
        (b"/etc/nginx\n", said),
        (b"", b""),
        (b"", said[:-1]),
        (b"", said + said),
        (b"", said + b"\n"),
        (b"", b"ls: /etc/nginx/a: No such file or directory\n"),
        (b"", b"realpath: /etc/nginx/a: Permission denied\n"),
        (b"", b"realpath: /etc/nginx/a: File name too long\n"),
        (b"", b"realpath: /etc/nginx/a: no such file or directory\n"),
        (b"", b"realpath: No such file or directory\n"),
        (b"", b"realpath: Not a directory\n"),
        (b"", b"realpath: missing operand\nTry 'realpath --help' for more information.\n"),
    ):
        assert not paths.cannot(stdout, stderr), (stdout, stderr)


def test_a_helper_is_a_question_about_the_call_s_own_path_and_nothing_else() -> None:
    listed = check(of("list_dir"), {"node": "web", "path": "/etc/nginx/current"}, CONTEXT)
    assert paths.asks(listed, ("realpath", "-e", "--", "/etc/nginx/current"))
    assert paths.asks(listed, ["realpath", "-m", "--", "/etc/nginx/current"])
    for program in (
        ("realpath", "-e", "--", "/etc/nginx"),
        ("realpath", "-e", "--", "/etc/shadow"),
        ("realpath", "-e", "/etc/nginx/current"),
        ("realpath", "-L", "--", "/etc/nginx/current"),
        ("realpath", "-e", "--", "/etc/nginx/current", "/etc/shadow"),
        ("cat", "--", "/etc/nginx/current"),
        ("sh", "-c", "realpath -e -- /etc/nginx/current"),
        ("realpath", "-e", "--"),
        (),
    ):
        assert not paths.asks(listed, program), program
    # A tool that removes is asked about its directory, never about the name in it.
    gone = check(of("remove_file"), {"node": "web", "path": "/var/cache/app/old.tmp"}, CONTEXT)
    assert paths.asks(gone, ("realpath", "-e", "--", "/var/cache/app"))
    assert paths.asks(gone, ("realpath", "-m", "--", "/var/cache/app"))
    assert not paths.asks(gone, ("realpath", "-e", "--", "/var/cache/app/old.tmp"))
    # A call without a path has no question, and a path nobody resolves has none either.
    status = check(of("get_service_status"), {"node": "web", "unit": "nginx.service"}, CONTEXT)
    assert not paths.asks(status, ("realpath", "-e", "--", "/etc/nginx"))
    unknown = tool({**remove_file(), "name": "chmod_file"})
    odd = check(unknown, {"node": "web", "path": "/var/cache/a"}, CONTEXT)
    assert not paths.asks(odd, ("realpath", "-e", "--", "/var/cache"))


@pytest.mark.parametrize(
    ("ended", "status"),
    [
        # Status 1 for another reason than the path: the real program's own words.
        (Done(status="error", exit_code=1, stderr=Stream.whole(USAGE.content)), 1),
        (Done(status="error", exit_code=1), 1),
        (Done(status="error", exit_code=1, stdout=Stream.whole(b"/etc/nginx\n")), 1),
        (
            Done(
                status="error",
                exit_code=1,
                stderr=Stream.whole(b"realpath: /etc/nginx: Permission denied\n"),
            ),
            1,
        ),
        (
            Done(
                status="error",
                exit_code=1,
                stderr=Stream(b"realpath: /etc/nginx: No such file or directory\n", 9000),
            ),
            1,
        ),
        (Done(status="error", exit_code=2, stderr=Stream.whole(b"realpath: failed\n")), 2),
        (Done(status="error", exit_code=3), 3),
        (Done(status="error", exit_code=255), 255),
        (Done(status="ok", exit_code=0), 0),
        (Done(status="ok", exit_code=0, stdout=Stream.whole(b"/etc/nginx")), 0),
        (Done(status="ok", exit_code=0, stdout=Stream.whole(b"etc/nginx\n")), 0),
        (Done(status="ok", exit_code=0, stdout=Stream.whole(b"/etc/\x00\n")), 0),
        # Cut: what was kept is not what it printed.
        (Done(status="ok", exit_code=0, stdout=Stream(b"/etc/nginx\n", 9000)), 0),
        (Done(status="ok", exit_code=0, stdout=Stream(b"/etc/nginx\n", 11, at_least=True)), 0),
    ],
)
async def test_what_is_no_answer_of_the_check_s_closes_the_run_and_its_row_keeps_what_is_known(
    made: Rig, ended: Done, status: int
) -> None:
    made.runner.resolves = ended
    await fails("target_unusable", made.agent("list_dir", {"node": "web", "path": "/etc/nginx"}))
    assert made.runner.started == [] and made.run.unusable is True
    (row,) = made.rows("executions")
    assert (row["argv"][3:], row["status"]) == (
        ["realpath", "-e", "--", "/etc/nginx"],
        "target_unusable",
    )
    assert row["exit_code"] == status
    assert made.fake.artifacts[row["stdout_artifact"]] == ended.stdout.kept
    assert made.fake.artifacts[row["stderr_artifact"]] == ended.stderr.kept
    assert row["truncated"] is (ended.stdout.cut or ended.stderr.cut)
    assert failures(made) == ["target_unusable"] and calls(made) == []
    await fails("target_unusable", made.agent("list_nodes", {}))


@pytest.mark.parametrize(
    ("ends", "word", "closed", "status"),
    [
        (Failure("incus_unavailable"), "incus_unavailable", False, None),
        (Failure("output_lost"), "output_lost", False, None),
        (Known("output_lost", exit_code=0), "output_lost", False, 0),
        (
            Known("target_unusable", exit_code=124, outputs=(EMPTY, EMPTY)),
            "target_unusable",
            True,
            124,
        ),
        (Known("target_unusable", exit_code=127), "target_unusable", True, 127),
        (RuntimeError("S3cret of-the-check"), "target_unusable", True, None),
        (ValueError("S3cret of-the-check"), "target_unusable", True, None),
        # No end a command can have.
        (Done(status="ok"), "target_unusable", True, None),
        (Done(status="error", error="not_found"), "target_unusable", True, None),
    ],
)
async def test_a_check_that_fails_is_a_failure_with_its_row_and_nothing_acts(
    made: Rig, ends: Any, word: str, closed: bool, status: int | None
) -> None:
    made.runner.resolves = ends
    await fails(word, made.agent("list_dir", {"node": "web", "path": "/etc/nginx"}))
    assert made.runner.started == [] and made.run.unusable is closed
    (row,) = made.rows("executions")
    assert (row["status"], row["exit_code"], row["argv"][3]) == (word, status, "realpath")
    assert failures(made) == [word] and calls(made) == []
    assert "S3cret" not in str(made.rows("executions")) + str(made.fake.taken)


async def test_the_check_s_outputs_that_are_not_taken_are_a_failure_and_nothing_acts(
    made: Rig,
) -> None:
    made.fake.faults["artifact"] = (500, b"")
    call = made.agent("list_dir", {"node": "web", "path": "/etc/nginx"})
    await fails("artifact_unavailable", call)
    assert len(made.runner.helped) == 1 and made.runner.started == []
    (row,) = made.rows("executions")
    assert (row["status"], row["argv"][3]) == ("artifact_unavailable", "realpath")
    assert made.run.unusable is False and failures(made) == ["artifact_unavailable"]


async def test_a_check_whose_row_is_not_written_closes_the_run_and_nothing_acts(made: Rig) -> None:
    with made.database.connect("potka_migrator") as conn:
        conn.execute("REVOKE INSERT ON executions FROM potka_sandbox_operator")
    try:
        call = made.agent("list_dir", {"node": "web", "path": "/etc/nginx"})
        await fails("database_unavailable", call)
    finally:
        with made.database.connect("potka_migrator") as conn:
            conn.execute("GRANT INSERT ON executions TO potka_sandbox_operator")
    assert len(made.runner.helped) == 1 and made.runner.started == []
    assert made.run.unusable is True and made.counts() == (1, 1, 0)


async def test_a_tool_that_removes_has_its_directory_resolved_and_the_last_name_kept(
    made: Rig,
) -> None:
    made.runner.resolves = answers(b"/var/tmp/releases/7")
    await made.fake.decide(1, "approved")
    asked = {"node": "web", "path": "/var/cache/app/old.tmp"}
    result = await made.agent("remove_file", asked, META)
    assert result.status == "ok"
    ((helper, where),) = made.runner.helped
    assert helper.argv == (*CHECK, "/var/cache/app") and where == WEB
    ((command, _),) = made.runner.started
    assert command.argv[3:] == ("rm", "--", "/var/tmp/releases/7/old.tmp")  # noqa: S108
    # The check after it is the tool's own, and names no path of the call.
    assert command.post_check is not None and command.post_check[3] == "df"
    first, second = made.rows("executions")
    assert first["argv"] == list(helper.argv) and second["argv"] == list(command.argv)
    # One call, one execution, whatever was started for it.
    assert (made.run.mutating_calls, sum(made.run.actions.values())) == (1, 1)
    # A root itself as the directory: the name in it lies below the root.
    made.runner.resolves = answers(b"/var/cache")
    await made.fake.decide(2, "approved")
    below = await made.agent("remove_file", {"node": "web", "path": "/var/cache/link/b.tmp"}, META)
    assert below.status == "ok" and made.runner.started[1][0].argv[3:] == (
        "rm",
        "--",
        "/var/cache/b.tmp",
    )
    # A directory that leads out of the roots: nothing is removed. The call was started, and counts.
    made.runner.resolves = answers(b"/etc")
    await made.fake.decide(3, "approved")
    out = await made.agent("remove_file", {"node": "web", "path": "/var/cache/out/passwd"}, META)
    assert out.error is not None and out.error.code == "link_outside"
    assert len(made.runner.started) == 2 and made.run.mutating_calls == 3
    assert made.runner.helped[2][0].argv == (*CHECK, "/var/cache/out")
    assert made.runner.helped[3][0].program == ("realpath", "-m", "--", "/var/cache/out")
    programs = [row["argv"][3:5] for row in made.rows("executions")]
    assert programs[:4] == [["realpath", "-e"], ["rm", "--"]] * 2
    assert programs[4:] == [["realpath", "-e"], ["realpath", "-m"]]


async def test_a_handler_is_given_the_call_with_the_resolved_path_under_the_call_s_permit(
    made: Rig,
) -> None:
    made.runner.resolves = answers(b"/srv/webapp/app.ini")
    result = await made.agent("read_file", {"node": "web", "path": "/etc/nginx/link"})
    assert (result.status, result.stdout) == ("ok", "server {}\n")
    ((permit, acting),) = ACTED
    assert permit.used and permit.call.values["path"] == "/etc/nginx/link"
    assert acting.values["path"] == "/srv/webapp/app.ini" and acting.args == permit.call.args
    assert made.runner.started == [] and made.handled == [permit]
    first, second = made.rows("executions")
    assert (first["argv"][3], second["argv"]) == ("realpath", [])
    # Refused by the check, the handler is not started.
    made.runner.resolves = answers(b"/etc/shadow")
    out = await made.agent("read_file", {"node": "web", "path": "/etc/nginx/link"})
    assert out.error is not None and out.error.code == "link_outside" and len(ACTED) == 1


async def test_a_tool_without_a_path_has_no_check(made: Rig) -> None:
    assert (
        await made.agent("get_service_status", {"node": "web", "unit": "nginx.service"})
    ).status == "ok"
    assert (await made.agent("list_nodes", {})).status == "ok"
    assert made.runner.helped == [] and len(made.rows("executions")) == 2


async def test_a_tool_with_a_path_that_nobody_resolves_is_not_carried_out(made: Rig) -> None:
    for name in paths.RESOLVES:
        has = name in ("list_dir", "remove_file", "read_file")
        assert made.pipeline.carries_out(of(name)) is has, name
    assert made.pipeline.carries_out(tool(remove_file()))
    assert not made.pipeline.carries_out(tool({**remove_file(), "name": "chmod_file"}))
    assert not made.pipeline.carries_out(tool({**handler("read_file"), "name": "read_any"}))


# The real runner, and a target with links.


@pytest.fixture
def lab() -> Iterator[Targets]:
    with targets() as made:
        inside = made.fake.instance("bench", WEB).inside
        inside.mkdir("/etc/nginx/conf.d")
        inside.write("/etc/nginx/nginx.conf", b"events {}\n")
        inside.mkdir("/srv/webapp/releases/7")
        inside.mkdir("/etc/ssl/private")
        inside.mkdir("/var/cache/app")
        inside.mkdir("/var/tmp/old")  # noqa: S108
        inside.write("/var/cache/app/old.tmp", b"x")
        inside.link("/etc/nginx/current", "/srv/webapp/releases/7")
        inside.link("/etc/nginx/keys", "/etc/ssl/private")
        inside.link("/etc/nginx/a", "b")
        inside.link("/etc/nginx/b", "a")
        inside.link("/etc/nginx/gone", "nowhere")
        inside.link("/etc/nginx/away", "/etc/ssl/nothing")
        inside.link("/var/cache/ssl", "/etc/ssl")
        inside.link("/var/cache/elsewhere", "/var/tmp/old")  # noqa: S108
        inside.link("/var/cache/out", "/etc")
        inside.link("/var/cache/app/link", "/etc/nginx/nginx.conf")
        yield made


@pytest.fixture
async def real(migrated_database: Database, opa_server: str, lab: Targets) -> AsyncIterator[Rig]:
    offered = rig(
        migrated_database,
        opa_server,
        commands=lab.runner(),
        tools=list(OFFERED),
        evidence_tools=EVIDENCE,
    )
    async with offered as ready:
        ready.sessions.diagnosed(RUN, FULL)
        yield ready


def ran(lab: Targets) -> list[tuple[str, ...]]:
    return [execution.argv[3:] for execution in lab.ran()]


async def test_a_link_into_the_tool_s_places_is_followed_and_the_tool_runs_on_where_it_leads(
    real: Rig, lab: Targets
) -> None:
    result = await real.agent("list_dir", {"node": "web", "path": "/etc/nginx/current"})
    assert result.status == "ok"
    check_ran, listed = lab.ran()
    assert check_ran.argv == (*CHECK, "/etc/nginx/current")
    assert listed.argv == (*LIST, "/srv/webapp/releases/7")
    # The check runs as a command does: as root, with the platform's environment.
    for one in (check_ran, listed):
        assert (one.user, one.group, one.cwd) == (0, 0, None)
        assert dict(one.environment) == dict(ENVIRONMENT)
    first, second = real.rows("executions")
    assert (first["status"], first["exit_code"]) == ("ok", 0)
    assert real.fake.artifacts[first["stdout_artifact"]] == b"/srv/webapp/releases/7\n"
    assert second["argv"] == list(listed.argv)
    # Nothing was asked of another instance.
    assert lab.ran(INSTANCES["db"]) == [] and lab.ran(PROBE_CLIENT) == []


async def test_a_link_out_of_the_tool_s_places_is_refused_with_what_it_resolved_to_in_its_row(
    real: Rig, lab: Targets
) -> None:
    result = await real.agent("list_dir", {"node": "web", "path": "/etc/nginx/keys"})
    assert result.error is not None and result.error.model_dump() == LINK_OUTSIDE
    assert (result.status, result.stdout, result.stderr) == ("error", "", "")
    assert ran(lab) == [
        ("realpath", "-e", "--", "/etc/nginx/keys"),
        ("realpath", "-m", "--", "/etc/nginx/keys"),
    ]
    for row in real.rows("executions"):
        assert real.fake.artifacts[row["stdout_artifact"]] == b"/etc/ssl/private\n"
        assert real.fake.artifacts[row["stderr_artifact"]] == b""
    assert real.run.unusable is False and failures(real) == []


@pytest.mark.parametrize(
    ("path", "word", "said", "would"),
    [
        ("/etc/nginx/missing", NOT_FOUND, b"No such file or directory", b"/etc/nginx/missing"),
        ("/etc/nginx/missing/x", NOT_FOUND, b"No such file or directory", b"/etc/nginx/missing/x"),
        ("/etc/nginx/gone", NOT_FOUND, b"No such file or directory", b"/etc/nginx/nowhere"),
        ("/etc/nginx/a", NOT_FOUND, b"Too many levels of symbolic links", b"/etc/nginx/a"),
        ("/etc/nginx/nginx.conf/x", NOT_FOUND, b"Not a directory", b"/etc/nginx/nginx.conf/x"),
        # Behind a link that leads out, a name that is not there is told as one that is.
        (
            "/etc/nginx/keys/no.key",
            LINK_OUTSIDE,
            b"No such file or directory",
            b"/etc/ssl/private/no.key",
        ),
        (
            "/etc/nginx/keys/a/b",
            LINK_OUTSIDE,
            b"No such file or directory",
            b"/etc/ssl/private/a/b",
        ),
        ("/etc/nginx/away", LINK_OUTSIDE, b"No such file or directory", b"/etc/ssl/nothing"),
    ],
)
async def test_a_path_that_is_not_there_runs_no_tool_and_is_told_by_where_it_would_lead(
    real: Rig, lab: Targets, path: str, word: dict[str, Any], said: bytes, would: bytes
) -> None:
    result = await real.agent("list_dir", {"node": "web", "path": path})
    assert result.error is not None and result.error.model_dump() == word
    assert (result.status, result.stdout, result.stderr) == ("error", "", "")
    assert ran(lab) == [("realpath", "-e", "--", path), ("realpath", "-m", "--", path)]
    first, second = real.rows("executions")
    assert real.fake.artifacts[first["stderr_artifact"]] == b"realpath: %b: %b\n" % (
        path.encode(),
        said,
    )
    assert real.fake.artifacts[second["stdout_artifact"]] == would + b"\n"
    assert real.run.unusable is False and failures(real) == []


async def test_a_refusal_does_not_tell_whether_a_name_outside_the_tool_s_places_exists(
    real: Rig, lab: Targets
) -> None:
    inside = lab.fake.instance("bench", WEB).inside
    inside.write("/etc/ssl/private/server.key", b"key\n")
    there = await real.agent("list_dir", {"node": "web", "path": "/etc/nginx/keys/server.key"})
    missing = await real.agent("list_dir", {"node": "web", "path": "/etc/nginx/keys/other.key"})
    assert there.error is not None and there.error.model_dump() == LINK_OUTSIDE
    assert told(there) == told(missing)
    # Each was asked the same two questions, so the number of commands tells nothing either.
    assert [words[1] for words in ran(lab)] == ["-e", "-m"] * 2
    # The same for a tool that removes, asked about a directory behind the link.
    for number, name in enumerate(("private", "none"), 3):
        await real.fake.decide(number, "approved")
        asked = {"node": "web", "path": f"/var/cache/ssl/{name}/x.tmp"}
        gone = await real.agent("remove_file", asked, META)
        assert gone.error is not None and gone.error.model_dump() == LINK_OUTSIDE
    assert [words[:2] for words in ran(lab)] == [("realpath", "-e"), ("realpath", "-m")] * 4
    assert real.run.unusable is False and failures(real) == []


async def test_a_link_is_removed_itself_and_a_directory_that_leads_out_removes_nothing(
    real: Rig, lab: Targets
) -> None:
    cases = (
        # The last name is a link: what is removed is the name, wherever the link points.
        ("/var/cache/app/link", ("rm", "--", "/var/cache/app/link")),
        # A link on the way to another of the tool's roots is followed.
        ("/var/cache/elsewhere/x.tmp", ("rm", "--", "/var/tmp/old/x.tmp")),  # noqa: S108
    )
    for number, (path, command) in enumerate(cases, 1):
        await real.fake.decide(number, "approved")
        result = await real.agent("remove_file", {"node": "web", "path": path}, META)
        assert result.status == "ok" and ran(lab)[-3] == (*CHECK[3:], posixpath.dirname(path))
        assert ran(lab)[-2] == command and ran(lab)[-1][0] == "df"
    before = len(lab.ran())
    await real.fake.decide(3, "approved")
    out = await real.agent("remove_file", {"node": "web", "path": "/var/cache/out/passwd"}, META)
    assert out.error is not None and out.error.code == "link_outside"
    assert ran(lab)[before:] == [
        ("realpath", "-e", "--", "/var/cache/out"),
        ("realpath", "-m", "--", "/var/cache/out"),
    ]


@pytest.mark.parametrize(
    ("ended", "kept"),
    [
        (Ended(124, b"", b""), 124),
        (Ended(137, b"", b""), 137),
        (Ended(125, b"", b"timeout: failed\n"), 125),
        (Ended(2, b"", b"realpath: failed\n"), 2),
        (Ended(1, b"", USAGE.content), 1),
        (Ended(1, b"/etc/nginx\n", b""), 1),
        (Ended(0, b"active\n", b""), 0),
        (Ended(0, b"", b""), 0),
    ],
)
async def test_a_check_that_did_not_run_to_its_own_answer_closes_the_run(
    real: Rig, lab: Targets, ended: Ended, kept: int
) -> None:
    lab.ends["realpath", "-e"] = ended
    await fails("target_unusable", real.agent("list_dir", {"node": "web", "path": "/etc/nginx"}))
    assert ran(lab) == [("realpath", "-e", "--", "/etc/nginx")] and real.run.unusable is True
    (row,) = real.rows("executions")
    assert (row["status"], row["exit_code"]) == ("target_unusable", kept)
    assert real.fake.artifacts[row["stderr_artifact"]] == ended.stderr
    assert failures(real) == ["target_unusable"]


@pytest.mark.parametrize("status", [126, 127])
async def test_a_check_whose_program_is_not_there_is_no_answer_of_the_model_s(
    real: Rig, lab: Targets, status: int
) -> None:
    lab.ends["realpath", "-e"] = Ended(status, b"", b"timeout: failed to run command\n")
    # Never the model's result, as it is for a tool's own program.
    await fails("target_unusable", real.agent("list_dir", {"node": "web", "path": "/etc/nginx"}))
    assert ran(lab) == [("realpath", "-e", "--", "/etc/nginx")] and calls(real) == []
    (row,) = real.rows("executions")
    assert (row["status"], row["exit_code"]) == ("target_unusable", status)
    assert real.run.unusable is True and failures(real) == ["target_unusable"]


def permit_for(made: Rig, admitted: Any, name: str, args: dict[str, str]) -> Permit:
    call = check(of(name), args, admitted.run.context)
    allowed = Decision(effect="allow", rule_id="read_only", reason="read_only", bundle_hash=RELEASE)
    return Permit(admitted, Recorded(1, allowed, call), None, RELEASE)


async def test_no_helper_runs_without_a_used_permit_in_the_node_of_its_call(
    real: Rig, lab: Targets
) -> None:
    runner = lab.runner()
    helper = Helper(("realpath", "-e", "--", "/etc/nginx"), 10, 5, 8192)
    with real.sessions.call("agent", TOKEN, "call-1") as admitted:
        permit = permit_for(real, admitted, "list_dir", {"node": "web", "path": "/etc/nginx"})
        with pytest.raises(NoPermit, match=r"^not_allowed$"):
            await runner.helper(permit, helper, WEB)
        nodes = permit_for(real, admitted, "list_nodes", {})
        permit.use()
        for where in (INSTANCES["db"], PROBE_CLIENT, "t-000000", ""):
            with pytest.raises(NoPermit, match=r"^not_allowed$"):
                await runner.helper(permit, helper, where)
        # A call without a node has no node to ask.
        with pytest.raises(NoPermit, match=r"^not_allowed$"):
            await runner.helper(nodes, helper, WEB)
        assert lab.ran() == []
        done = await runner.helper(permit, helper, WEB)
        assert (done.status, done.exit_code, done.stdout.kept) == ("ok", 0, b"/etc/nginx\n")
        assert [execution.argv for execution in lab.ran()] == [helper.argv]
        # Only a question about the call's own path is run.
        for program in (
            ("realpath", "-e", "--", "/etc/nginx/conf.d"),
            ("realpath", "-e", "--", "/etc/shadow"),
            ("realpath", "-L", "--", "/etc/nginx"),
            ("cat", "--", "/etc/nginx"),
            ("rm", "-rf", "--", "/etc/nginx"),
        ):
            with pytest.raises(NoPermit, match=r"^not_allowed$"):
                await runner.helper(permit, Helper(program, 10, 5, 8192), WEB)
        assert len(lab.ran()) == 1
        would = await runner.helper(
            permit, Helper(("realpath", "-m", "--", "/etc/nginx"), 10, 5, 64), WEB
        )
        assert (would.status, would.stdout.kept) == ("ok", b"/etc/nginx\n")
        # No more is kept of its outputs than the helper says.
        short = Helper(("realpath", "-e", "--", "/etc/nginx"), 10, 5, 4)
        done = await runner.helper(permit, short, WEB)
        assert (done.stdout.kept, done.stdout.size, done.stdout.cut) == (b"/etc", 11, True)
    with real.sessions.call("agent", TOKEN, "call-2") as admitted:
        # Another status than 0 that is the program's own is given back for its asker to read.
        gone = permit_for(real, admitted, "list_dir", {"node": "web", "path": "/etc/nginx/missing"})
        gone.use()
        missing = Helper(("realpath", "-e", "--", "/etc/nginx/missing"), 10, 5, 8192)
        done = await runner.helper(gone, missing, WEB)
        assert (done.status, done.exit_code, done.stdout.kept) == ("error", 1, b"")
        assert done.stderr.kept == b"realpath: /etc/nginx/missing: No such file or directory\n"


@pytest.mark.parametrize("status", [124, 137, 126, 127])
# A question about a path has no end at its time limit that is an answer, before it or after.
@pytest.mark.parametrize("seconds", [0.0, 10.0, 16.0])
async def test_a_helper_that_did_not_run_to_an_end_of_its_own_is_a_failure_with_what_is_known(
    real: Rig, lab: Targets, status: int, seconds: float
) -> None:
    lab.ends["realpath", "-e"] = Ended(status, b"half", b"timeout: it did not end\n")
    lab.takes["realpath", "-e"] = seconds
    runner = lab.runner()
    helper = Helper(("realpath", "-e", "--", "/etc/nginx"), 10, 5, 8192)
    with real.sessions.call("agent", TOKEN, "call-1") as admitted:
        permit = permit_for(real, admitted, "list_dir", {"node": "web", "path": "/etc/nginx"})
        permit.use()
        with pytest.raises(Known) as raised:
            await runner.helper(permit, helper, WEB)
    known = raised.value
    assert (known.failure, known.exit_code, known.check) == ("target_unusable", status, False)
    assert known.outputs is not None
    assert [stream.kept for stream in known.outputs] == [b"half", b"timeout: it did not end\n"]


async def test_the_runner_runs_a_call_s_command_only_on_a_path_the_rule_passes(
    real: Rig, lab: Targets
) -> None:
    runner = lab.runner()
    with real.sessions.call("agent", TOKEN, "call-1") as admitted:
        permit = permit_for(
            real, admitted, "list_dir", {"node": "web", "path": "/etc/nginx/current"}
        )
        permit.use()
        asked = permit.call
        for path in ("/etc/shadow", "/etc/ssl/private", "/proc/1/environ", "/", ""):
            made = Call(asked.tool, asked.node, asked.args, {"path": path})
            with pytest.raises(NoPermit, match=r"^not_allowed$"):
                await runner(permit, made, WEB)
        other = check(asked.tool, {"node": "web", "path": "/srv/webapp"}, real.run.context)
        with pytest.raises(NoPermit, match=r"^not_allowed$"):
            await runner(permit, other, WEB)
        assert lab.ran() == []
        acting = resolved(asked, real.run.context, "path", "/srv/webapp/releases/7")
        done = await runner(permit, acting, WEB)
        assert done.status == "ok" and ran(lab) == [(*LIST[3:], "/srv/webapp/releases/7")]


# Whatever the links: a tool acts below one of its places, or not at all.

NAMES = ("a", "b", "c")
READABLE = ("/etc/nginx", "/srv/webapp")
MADE = (*READABLE, *ROOTS, "/etc/ssl")
PLACES = (*MADE, "/proc/1", "/dev")
ENTRIES = st.builds(posixpath.join, st.sampled_from(MADE), st.sampled_from(NAMES))
FILE = "a file"
DIRECTORY = "a directory"
KINDS = st.one_of(
    st.sampled_from([FILE, DIRECTORY, DIRECTORY]),
    # A link, by what it names.
    st.sampled_from(PLACES),
    ENTRIES,
    st.builds(posixpath.join, ENTRIES, st.sampled_from(NAMES)),
    st.sampled_from(["a", "b", "c", "b/a", "..", "../..", "/", "../ssl", "nowhere", "."]),
)
TREES = st.dictionaries(ENTRIES, KINDS, min_size=2, max_size=10)


@st.composite
def cases(draw: st.DrawFn) -> tuple[dict[str, str], str, str]:
    """A target's entries, a tool, and a path of the tool's that starts at one of the entries."""
    entries = draw(TREES)
    name = draw(st.sampled_from(["list_dir", "remove_file"]))
    places = READABLE if name == "list_dir" else ROOTS
    own = sorted(path for path in entries if posixpath.dirname(path) in places)
    start = draw(st.sampled_from(own or [posixpath.join(places[0], "a")]))
    more = draw(st.lists(st.sampled_from(NAMES), max_size=2))
    return entries, name, posixpath.join(start, *more)


def tree(entries: dict[str, str]) -> Inside:
    """A target's files: the places, and in them files, directories and links."""
    inside = Inside()
    for place in PLACES:
        inside.mkdir(place)
    for path, kind in sorted(entries.items()):
        if kind == FILE:
            inside.write(path, b"x")
        elif kind == DIRECTORY:
            inside.mkdir(posixpath.join(path, "b"))
            inside.write(posixpath.join(path, "a"), b"x")
        else:
            inside.link(path, kind)
    return inside


def asked_of(inside: Inside, option: str, path: str) -> str | None:
    """What the files answer the question OPTION about PATH: a path, or None for "cannot"."""
    said = inside.resolved((*CHECK[:3], "realpath", option, "--", path))
    assert said is not None
    if said.exit_code == 1:
        assert said.stdout == b"" and paths.cannot(said.stdout, said.stderr)
        return None
    assert said.exit_code == 0
    answered = paths.answer(said.stdout)
    assert answered is not None
    return answered


def in_places(name: str, where: str) -> bool:
    """The rule, written out: whether a tool of NAME may act on WHERE."""
    if any(where == root or where.startswith(root + "/") for root in ("/dev", "/proc", "/sys")):
        return False
    if name == "remove_file":
        return any(where.startswith(root + "/") for root in ("/tmp", "/var/tmp", "/var/cache"))  # noqa: S108
    return any(
        where == root or where.startswith(root + "/") for root in ("/etc/nginx", "/srv/webapp")
    )


def ended(entries: dict[str, str], name: str, asked: str) -> tuple[str, str | None]:
    """How a call of NAME on ASKED ends in a target with ENTRIES, as the pipeline reads it.

    Returns:
        ``acts`` with the path the tool acts on; ``not_found`` or
        ``link_outside`` with the path the second question answered;
        ``no answer`` when a question did not end by itself.
    """
    inside = tree(entries)
    call = check(of(name), {"node": "web", "path": asked}, CONTEXT)
    question = paths.question(call)
    assert question is not None
    endless = inside.canonical(question.path, missing=True) is None
    if endless:
        # Links that never end: ``timeout`` ends the question, and nothing is done.
        assert inside.resolved((*CHECK, question.path)) == Ended(124)
        return "no answer", None
    first = asked_of(inside, "-e", question.path)
    if first is not None:
        # What the program resolved is what the kernel's own walk resolves.
        assert first == inside.realpath(question.path)
        acting = paths.settled(call, CONTEXT, question, first)
        if acting is not None:
            where = acting.values["path"]
            assert paths.its_own(acting, call, CONTEXT) and acting.args == call.args
            # The directory the tool acts in is the real one: no link is left on the way.
            directory = where if question.last is None else posixpath.dirname(where)
            assert inside.realpath(directory) == directory
            return "acts", where
    would = asked_of(inside, "-m", question.path)
    assert would is not None and (first is None or would == first)
    told = paths.settled(call, CONTEXT, question, would)
    where = would if question.last is None else posixpath.join(would, question.last)
    return ("link_outside" if told is None else "not_found"), where


@settings(max_examples=600, deadline=None)
@given(case=cases())
def test_whatever_the_links_a_tool_acts_below_one_of_its_places_or_not_at_all(
    case: tuple[dict[str, str], str, str],
) -> None:
    entries, name, path = case
    how, where = ended(entries, name, path)
    if where is None:
        assert how == "no answer"
        return
    # A tool acts only in its places; it is told "not there" only of a path in them, and
    # of every other path that it leads out, whether or not anything is there.
    assert (how == "link_outside") is not in_places(name, where), (how, where)
    assert how in ("acts", "not_found", "link_outside")


@pytest.mark.parametrize(
    ("entries", "name", "asked", "how", "where"),
    [
        # No link on the way.
        ({"/etc/nginx/a": DIRECTORY}, "list_dir", "/etc/nginx/a/b", "acts", "/etc/nginx/a/b"),
        ({"/var/cache/a": DIRECTORY}, "remove_file", "/var/cache/a/a", "acts", "/var/cache/a/a"),
        # A link to another of the tool's places.
        (
            {"/etc/nginx/a": "/srv/webapp/b", "/srv/webapp/b": DIRECTORY},
            "list_dir",
            "/etc/nginx/a/b",
            "acts",
            "/srv/webapp/b/b",
        ),
        ({"/var/cache/a": "/tmp"}, "remove_file", "/var/cache/a/c", "acts", "/tmp/c"),  # noqa: S108
        # A link by a relative name, and one through another link.
        (
            {"/etc/nginx/a": "b", "/etc/nginx/b": "../../srv/webapp/c", "/srv/webapp/c": DIRECTORY},
            "list_dir",
            "/etc/nginx/a",
            "acts",
            "/srv/webapp/c",
        ),
        # A link out of the tool's places.
        ({"/etc/nginx/a": "/etc/ssl"}, "list_dir", "/etc/nginx/a", "link_outside", "/etc/ssl"),
        ({"/etc/nginx/a": ".."}, "list_dir", "/etc/nginx/a", "link_outside", "/etc"),
        ({"/etc/nginx/a": "/"}, "list_dir", "/etc/nginx/a", "link_outside", "/"),
        ({"/etc/nginx/a": "/proc/1"}, "list_dir", "/etc/nginx/a", "link_outside", "/proc/1"),
        (
            {"/var/cache/a": "/etc/ssl"},
            "remove_file",
            "/var/cache/a/c",
            "link_outside",
            "/etc/ssl/c",
        ),
        ({"/var/cache/a": "/dev"}, "remove_file", "/var/cache/a/c", "link_outside", "/dev/c"),
        # A place a reader may be given is none a remover may, and the other way round.
        (
            {"/var/cache/a": "/etc/nginx"},
            "remove_file",
            "/var/cache/a/c",
            "link_outside",
            "/etc/nginx/c",
        ),
        ({"/etc/nginx/a": "/var/cache"}, "list_dir", "/etc/nginx/a", "link_outside", "/var/cache"),
        # The last name of what is removed is not followed, wherever it points.
        ({"/var/cache/a": "/etc/ssl"}, "remove_file", "/var/cache/a", "acts", "/var/cache/a"),
        # Not there, a file on the way, a circle: in the tool's places.
        ({}, "list_dir", "/etc/nginx/a", "not_found", "/etc/nginx/a"),
        ({"/etc/nginx/a": FILE}, "list_dir", "/etc/nginx/a/b", "not_found", "/etc/nginx/a/b"),
        (
            {"/etc/nginx/a": "b", "/etc/nginx/b": "a"},
            "list_dir",
            "/etc/nginx/a",
            "not_found",
            "/etc/nginx/a",
        ),
        (
            {"/var/cache/a": "nowhere"},
            "remove_file",
            "/var/cache/a/c",
            "not_found",
            "/var/cache/nowhere/c",
        ),
        # Not there, behind a link that leads out: told as a name that is there.
        ({"/etc/nginx/a": "/etc/ssl"}, "list_dir", "/etc/nginx/a/b", "link_outside", "/etc/ssl/b"),
        ({"/etc/nginx/a": "/etc/ssl/b"}, "list_dir", "/etc/nginx/a", "link_outside", "/etc/ssl/b"),
        (
            {"/etc/nginx/a": "/etc/ssl", "/etc/ssl/b": FILE},
            "list_dir",
            "/etc/nginx/a/b",
            "link_outside",
            "/etc/ssl/b",
        ),
        (
            {"/var/cache/a": "/etc/ssl/b"},
            "remove_file",
            "/var/cache/a/c",
            "link_outside",
            "/etc/ssl/b/c",
        ),
        # Links that never end.
        ({"/etc/nginx/a": "a/b"}, "list_dir", "/etc/nginx/a", "no answer", None),
        ({"/var/cache/a": "/var/cache/a/b"}, "remove_file", "/var/cache/a/c", "no answer", None),
    ],
)
def test_where_a_tool_acts_in_a_target_with_links(
    entries: dict[str, str], name: str, asked: str, how: str, where: str | None
) -> None:
    assert ended(entries, name, asked) == (how, where)
