"""The tool that patches a file: read, changed here, written whole, checked, or put back."""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass, field
from typing import Any, get_args

import pytest
from potka_executor import diffs, nginx, paths
from potka_executor.bundle import bundle_hash
from potka_executor.errors import Failure
from potka_executor.outputs import Stream
from potka_executor.patch import (
    FILE_CAP,
    KEEP,
    KILL_AFTER_S,
    PATCHES,
    Patches,
    entry_of,
    naming,
    rules,
    validates,
    validator,
)
from potka_executor.pipeline import Ask, Done, Helper, Known, NoPermit, Permit, Recorded
from potka_executor.policy import Decision
from potka_executor.sessions import Diagnosed
from potka_incus import client as incus
from potka_incus.environment import ENVIRONMENT
from potka_incus.inside import Ended
from potka_testing import patchable
from potka_testing.contract import Database
from potka_testing.executor import Targets, carried, targets
from potka_testing.opa import BUNDLE
from potka_testing.patches import unified
from potka_testing.pipelines import Rig, rig, unasked
from potka_testing.registrations import INSTANCES, PROBE_CLIENT, REGISTRY, RUN, TOKEN
from potka_tools.arguments import Call, check, resolved
from potka_tools.context import Context, Patchable
from potka_tools.registry import Tool

pytestmark = pytest.mark.anyio
RELEASE = bundle_hash(BUNDLE)
WEB, DB = INSTANCES["web"], INSTANCES["db"]
OFFERED = ("list_nodes", "read_file", "list_dir", "apply_config_patch")
META = {"rationale": "the port is wrong", "expected_effect": "it listens", "action_confidence": 7}
WRONG = Diagnosed(label="config.wrong_value", confidence=8 / 9)
DEFAULT = "/etc/nginx/sites-available/default"
LINKED = "/etc/nginx/sites-enabled/default"
SETTINGS = "/srv/conf/app.ini"
CHECKED = "/etc/app/app.ini"
SITE = "server {\n    listen 80;\n    server_name example.org;\n    root /srv/www;\n}\n"
PORT = SITE.replace("listen 80;", "listen 8080;")
APP = "[app]\nworkers = 2\nlog = /var/log/app.log\n"
MORE = APP.replace("workers = 2", "workers = 8")
NGINX_T = ("nginx", "-t")
APPCHECK = ("appcheck", "--strict")
UNDER = ("timeout", "--kill-after=5s")
VALIDATION_FAILED = {
    "code": "validation_failed",
    "argument": None,
    "message": "the check of the changed file failed, and the file is as it was",
}
PATCH_REJECTED = {
    "code": "patch_rejected",
    "argument": None,
    "message": "the patch does not apply to the file",
}
DIRECTIVE_NOT_ALLOWED = {
    "code": "directive_not_allowed",
    "argument": None,
    "message": "the patch writes a directive it may not write",
}
WORDS = {
    "not_found": "no such file or directory",
    "not_a_file": "not a regular file",
    "too_large": "the file is larger than the tool reads",
    "not_text": "the file is not text",
    "link_outside": "the path leads out of the places the tool may use",
}


def nodes() -> list[dict[str, Any]]:
    """Two nodes: nginx's files, a plain place without a check and one with, each on ``web``."""
    web = {
        "alias": "web",
        "instance": WEB,
        "kind": "container",
        "services": ["nginx.service"],
        "readable_paths": ["/var/log/nginx"],
        "patchable_paths": [
            patchable.nginx("/etc/nginx"),
            patchable.plain("/srv/conf"),
            patchable.plain("/etc/app", APPCHECK),
        ],
        "endpoints": [],
    }
    db = {
        "alias": "db",
        "instance": DB,
        "kind": "container",
        "services": ["postgresql.service"],
        "readable_paths": [],
        "patchable_paths": [patchable.plain("/etc/postgresql", ("pgcheck",))],
        "endpoints": [],
    }
    return [web, db]


def context(*said: dict[str, Any]) -> Context:
    """The run's nodes as the tools' checks hold them: without an instance's name."""
    bare = [{k: v for k, v in node.items() if k not in ("instance", "kind")} for node in said]
    return Context.model_validate_json(json.dumps({"nodes": bare}), strict=True)


CONTEXT = context(*nodes())


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def sha(content: bytes | str) -> str:
    data = content.encode() if isinstance(content, str) else content
    return hashlib.sha256(data).hexdigest()


@dataclass
class Spy:
    """The Incus client's file calls, keeping what they were asked.

    Attributes:
        client: The client that answers.
        read: Each read: the instance, the path and the most bytes.
        wrote: Each write that was asked for: the instance, the path,
            the content, the owner, the group and the mode.
        looked: The instances that were asked for.
        fails_read: An error every read ends as, when a test sets one.
        before_read: Called before each read is passed on.
        fails_write: The error a write ends as, by the write's number
            from 1; such a write changes nothing.
        before_write: Called before each write is passed on.
    """

    client: incus.Incus
    read: list[tuple[str, str, int | None]] = field(default_factory=list)
    wrote: list[tuple[str, str, bytes, int, int, int]] = field(default_factory=list)
    looked: list[str] = field(default_factory=list)
    fails_read: BaseException | None = None
    before_read: Callable[[], None] | None = None
    fails_write: dict[int, BaseException] = field(default_factory=dict)
    before_write: Callable[[], None] | None = None

    def read_file(self, name: str, path: str, *, most: int | None = None) -> incus.File:
        self.read.append((name, path, most))
        if self.fails_read is not None:
            raise self.fails_read
        if self.before_read is not None:
            self.before_read()
        return self.client.read_file(name, path, most=most)

    def write_file(
        self, name: str, path: str, content: bytes, *, uid: int, gid: int, mode: int
    ) -> None:
        self.wrote.append((name, path, content, uid, gid, mode))
        if self.before_write is not None:
            self.before_write()
        failure = self.fails_write.get(len(self.wrote))
        if failure is not None:
            raise failure
        self.client.write_file(name, path, content, uid=uid, gid=gid, mode=mode)

    def instance(self, name: str) -> incus.Instance:
        self.looked.append(name)
        return self.client.instance(name)


@pytest.fixture
def lab() -> Iterator[Targets]:
    with targets() as made:
        inside = made.fake.instance("bench", WEB).inside
        inside.mkdir("/etc/nginx/sites-available")
        inside.mkdir("/etc/nginx/sites-enabled")
        inside.write(DEFAULT, SITE.encode(), uid=0, gid=33, mode=0o640)
        inside.link(LINKED, DEFAULT)
        inside.mkdir("/srv/conf")
        inside.write(SETTINGS, APP.encode(), uid=1000, gid=1001, mode=0o600)
        inside.mkdir("/etc/app")
        inside.write(CHECKED, APP.encode())
        inside.mkdir("/etc/ssl/private")
        inside.write("/etc/ssl/private/server.key", b"S3cret key\n")
        inside.link("/srv/conf/key", "/etc/ssl/private/server.key")
        yield made


@pytest.fixture
def spy(lab: Targets) -> Spy:
    return Spy(lab.client)


async def ready(offered: Any) -> AsyncIterator[Rig]:
    async with offered as made:
        made.sessions.diagnosed(RUN, WRONG)
        # A patch is of medium risk: each is approved as it is asked for.
        for number in range(1, 40):
            await made.fake.decide(number, "approved")
        yield made


def offer(database: Database, opa: str, spy: Spy, **more: Any) -> Any:
    return rig(
        database,
        opa,
        handlers=carried(spy),
        tools=list(OFFERED),
        evidence_tools=["list_nodes"],
        nodes=nodes(),
        budgets={"max_mutating_calls": 40, "max_same_action_repeats": 40},
        **more,
    )


@pytest.fixture
async def made(
    migrated_database: Database, opa_server: str, lab: Targets, spy: Spy
) -> AsyncIterator[Rig]:
    """A pipeline whose commands run in the tests' Incus."""
    async for rigged in ready(offer(migrated_database, opa_server, spy, commands=lab.runner())):
        yield rigged


@pytest.fixture
async def stood(migrated_database: Database, opa_server: str, spy: Spy) -> AsyncIterator[Rig]:
    """A pipeline whose commands are a stand-in's: a test says how a validator ends."""
    async for rigged in ready(offer(migrated_database, opa_server, spy)):
        yield rigged


def of(name: str) -> Tool:
    found = REGISTRY.tool(name)
    assert found is not None
    return found


async def patch(made: Rig, path: str, diff: str, node: str = "web") -> Any:
    args = {"node": node, "path": path, "diff": diff}
    return await asyncio.wait_for(made.agent("apply_config_patch", args, META), 20)


async def fails(word: str, call: Any) -> None:
    with pytest.raises(Failure) as raised:
        await asyncio.wait_for(call, 20)
    assert (raised.value.failure, raised.value.status) == (word, 503)
    assert raised.value.__cause__ is None and raised.value.__context__ is None


def failures(made: Rig) -> list[str]:
    return [str(e.data["failure"]) for e in made.fake.taken if e.type == "potka.exec.failure"]


def ran(lab: Targets, instance: str = WEB) -> list[tuple[str, ...]]:
    return [execution.argv[2:] for execution in lab.ran(instance)]


def holds(lab: Targets, path: str) -> tuple[bytes, int, int, int]:
    node = lab.fake.instance("bench", WEB).inside.nodes[path]
    return node.content, node.uid, node.gid, node.mode


def tree(lab: Targets) -> dict[str, tuple[str, int, int, int]]:
    """Everything in the web node but a file's content: what is there, whose, with what mode."""
    inside = lab.fake.instance("bench", WEB).inside
    return {path: (n.kind, n.uid, n.gid, n.mode) for path, n in inside.nodes.items()}


def account(
    path: str, old: str, new: str, diff: str, *, added: int = 1, removed: int = 1, **more: Any
) -> dict[str, Any]:
    said = {
        "path": path,
        "hunks": 1,
        "lines_added": added,
        "lines_removed": removed,
        "checked": True,
        "before": sha(old),
        "after": sha(new),
        "diff": sha(diff),
    }
    return {**said, **more}


# A path's entry, its validator, and which helper is one.


def entry(path: str) -> Patchable:
    web = CONTEXT.node("web")
    assert web is not None
    return next(found for found in web.patchable_paths if found.path == path)


def test_a_path_s_entry_is_the_patchable_path_it_is_or_lies_below_by_whole_names() -> None:
    web = CONTEXT.node("web")
    assert web is not None
    assert entry_of(web, "/etc/nginx") is entry("/etc/nginx")
    assert entry_of(web, DEFAULT) is entry("/etc/nginx")
    assert entry_of(web, SETTINGS) is entry("/srv/conf")
    for outside in ("/etc/nginx2/site", "/etc/ngin", "/etc", "/srv/confx", "/srv", "/", ""):
        assert entry_of(web, outside) is None, outside


@pytest.mark.parametrize(
    "inner",
    [
        patchable.plain("/etc/nginx/snippets"),
        patchable.nginx("/etc/nginx/snippets"),
        patchable.nginx("/etc/nginx/snippets", directives=("listen",)),
        patchable.nginx("/etc/nginx/snippets", validator=None),
    ],
)
def test_no_patchable_path_lies_in_another(inner: dict[str, Any]) -> None:
    # One entry, and so one format, one list and one validator, for every file.
    for listed in ([patchable.nginx("/etc/nginx"), inner], [inner, patchable.nginx("/etc/nginx")]):
        with pytest.raises(ValueError, match="patchable paths inside each other"):
            context({**nodes()[0], "patchable_paths": listed})
    # Beside one another, each has its own.
    for beside in ("/etc/nginx2", "/etc/ngin", "/etc/nginx-snippets"):
        listed = [patchable.nginx("/etc/nginx"), {**inner, "path": beside}]
        held = context({**nodes()[0], "patchable_paths": listed}).nodes[0].patchable_paths
        assert [entry.path for entry in held] == ["/etc/nginx", beside]


def test_a_path_s_rules_are_its_format_its_list_its_validator_and_its_users() -> None:
    def held(said: dict[str, Any]) -> tuple[object, ...]:
        return rules(Patchable.model_validate_json(json.dumps(said), strict=True))

    nginx_s = patchable.nginx("/etc/nginx")
    assert held({**nginx_s, "path": "/srv/other"}) == held(nginx_s)
    # The same names in another order are the same list.
    assert len(nginx_s["directives"]) > 1
    turned = {**nginx_s, "directives": list(reversed(nginx_s["directives"]))}
    assert held(turned) == held(nginx_s)
    for other in (
        {**patchable.plain("/etc/nginx", NGINX_T)},
        {**nginx_s, "directives": ["listen"]},
        {**nginx_s, "validator": ["nginx", "-T"]},
        {**nginx_s, "validator_uid": 34},
        {**nginx_s, "validator_gid": 34},
    ):
        assert held(other) != held(nginx_s), other


def test_a_validator_is_the_path_s_command_as_the_path_s_user_under_the_time_limit() -> None:
    helper = validator(entry("/etc/nginx"), 30)
    assert helper == Helper(NGINX_T, 30, KILL_AFTER_S, KEEP, patchable.RUNNER, patchable.RUNNER)
    assert helper is not None and helper.argv == (*UNDER, "30s", "nginx", "-t")
    assert (KILL_AFTER_S, KEEP, patchable.RUNNER) == (5, 262_144, 33)
    assert validator(entry("/etc/app"), 7) == Helper(APPCHECK, 7, 5, KEEP, 33, 33)
    assert validator(entry("/srv/conf"), 30) is None
    # The formats a patch is held to are the two a registration can name.
    assert get_args(Patchable.model_fields["format"].annotation) == ("nginx", "plain")


def test_only_the_validator_of_a_path_of_the_call_s_node_as_its_user_is_one() -> None:
    args = {"node": "web", "path": DEFAULT, "diff": unified(SITE, PORT)}
    call = check(of("apply_config_patch"), args, CONTEXT)
    for program in (NGINX_T, APPCHECK):
        assert validates(call, CONTEXT, Helper(program, 30, 5, KEEP, 33, 33))
        # Whatever its limits are: they are the executor's own.
        assert validates(call, CONTEXT, Helper(program, 1, 1, 1, 33, 33))
    for helper in (
        # As root, as it would run without a user said, or as another user or group.
        Helper(NGINX_T, 30, 5, KEEP),
        Helper(NGINX_T, 30, 5, KEEP, 0, 33),
        Helper(NGINX_T, 30, 5, KEEP, 33, 0),
        Helper(NGINX_T, 30, 5, KEEP, 34, 33),
        Helper(NGINX_T, 30, 5, KEEP, 33, 34),
        # Another command, or the validator's with a word more, less or changed.
        Helper(("nginx", "-t", "-c", "/srv/x.conf"), 30, 5, KEEP, 33, 33),
        Helper(("nginx",), 30, 5, KEEP, 33, 33),
        Helper(("nginx", "-T"), 30, 5, KEEP, 33, 33),
        Helper(("sh", "-c", "nginx -t"), 30, 5, KEEP, 33, 33),
        Helper((), 30, 5, KEEP, 33, 33),
        # The validator of another node's path.
        Helper(("pgcheck",), 30, 5, KEEP, 33, 33),
    ):
        assert not validates(call, CONTEXT, helper), helper
    # On its own node that one is a validator.
    there = check(
        of("apply_config_patch"), {**args, "node": "db", "path": "/etc/postgresql/a"}, CONTEXT
    )
    assert validates(there, CONTEXT, Helper(("pgcheck",), 30, 5, KEEP, 33, 33))
    # A call of another tool has no validator, nor has one of a node the run does not have.
    reading = check(of("read_file"), {"node": "web", "path": DEFAULT}, CONTEXT)
    listing = check(of("list_nodes"), {}, CONTEXT)
    nowhere = Call(call.tool, "cache", call.args, call.values)
    for other in (reading, listing, nowhere):
        assert not validates(other, CONTEXT, Helper(NGINX_T, 30, 5, KEEP, 33, 33))
    # No helper runs as root, even for a path that named root: made past the check that
    # refuses such a path, since no registration holds one.
    web, db = CONTEXT.nodes
    for uid, gid in ((0, 33), (33, 0), (0, 0)):
        rooted = entry("/etc/nginx").model_copy(update={"validator_uid": uid, "validator_gid": gid})
        node = web.model_copy(update={"patchable_paths": (rooted,)})
        odd = CONTEXT.model_copy(update={"nodes": (node, db)})
        assert not validates(call, odd, Helper(NGINX_T, 30, 5, KEEP, uid, gid))
    named = entry("/etc/nginx").model_copy(update={"validator_uid": 34, "validator_gid": 35})
    node = web.model_copy(update={"patchable_paths": (named,)})
    odd = CONTEXT.model_copy(update={"nodes": (node, db)})
    assert validates(call, odd, Helper(NGINX_T, 30, 5, KEEP, 34, 35))


# A validator's lines.

SAID = (
    b'nginx: [emerg] unknown directive "listn" in /etc/nginx/sites-available/default:2\n'
    b"nginx: [warn] conflicting server name in /etc/nginx/sites-available/other:4\n"
    b"nginx: configuration file /etc/nginx/nginx.conf test failed\n"
)


@pytest.mark.parametrize(
    ("line", "shown"),
    [
        (b"error in /etc/a/site.conf:12", b"error in /given/site:12"),
        (b"/etc/a/site.conf", b"/given/site"),
        (b"/etc/a/site.conf: bad", b"/given/site: bad"),
        (b'open() "/etc/a/site.conf" failed', b'open() "/given/site" failed'),
        (b"file '/etc/a/site.conf', line 3", b"file '/given/site', line 3"),
        (b"(/etc/a/site.conf)", b"(/given/site)"),
        (b"[/etc/a/site.conf]", b"[/given/site]"),
        (b"conf=/etc/a/site.conf;", b"conf=/given/site;"),
        (b"in /etc/a/site.conf, twice: /etc/a/site.conf", b"in /given/site, twice: /given/site"),
        (b"\tin /etc/a/site.conf\r", b"\tin /given/site\r"),
        # The path as the model gave it is a name of the file too.
        (b"error in /given/site:3", b"error in /given/site:3"),
        (b"/given/site and /etc/a/site.conf", b"/given/site and /given/site"),
        # A line named by the given path in which the resolved one stands not whole: left out.
        (b"/given/site is /etc/a/site.conf.", None),
        (b"/given/site is x/etc/a/site.conf", None),
        (b"/given/site, see /etc/a/site.conf.bak", None),
        (b"/etc/a/site.conf: /etc/a/site.conf.d", None),
        # Another file's name that only holds the path names another file.
        (b"error in /etc/a/site.conf.d/x:1", None),
        (b"error in /etc/a/site.conf.bak", None),
        (b"error in /etc/a/site.conf~", None),
        (b"error in /srv/etc/a/site.conf", None),
        (b"error in x/etc/a/site.conf", None),
        (b"error in /etc/a/site.conf/x", None),
        (b"error in /etc/a/siteXconf", None),
        (b"error in /etc/a/site_conf", None),
        (b"error in /given/site.d/x", None),
        (b"error in /etc/a/other.conf:1", None),
        (b"the check failed", None),
        (b"", None),
    ],
)
def test_a_line_names_the_file_only_by_its_whole_path_and_is_shown_with_the_given_one(
    line: bytes, shown: bytes | None
) -> None:
    expected = b"" if shown is None else shown + b"\n"
    assert naming(line, "/etc/a/site.conf", "/given/site") == expected
    assert naming(line + b"\n", "/etc/a/site.conf", "/given/site") == expected


def test_the_lines_that_name_the_file_are_kept_in_their_order_and_the_others_left_out() -> None:
    assert naming(SAID, DEFAULT, LINKED) == (
        b'nginx: [emerg] unknown directive "listn" in /etc/nginx/sites-enabled/default:2\n'
    )
    assert naming(SAID, DEFAULT, DEFAULT) == SAID.split(b"\n")[0] + b"\n"
    both = b"a /p/f\nb\nc /p/f\n\nd /q/g"
    assert naming(both, "/p/f", "/q/g") == b"a /q/g\nc /q/g\nd /q/g\n"
    assert naming(b"", "/p/f", "/q/g") == b"" and naming(b"\n\n", "/p/f", "/q/g") == b""
    # A path is text and no pattern, as what it is shown as is.
    assert naming(b"in /p/a+b.c(1)", "/p/a+b.c(1)", r"/q/\1\g<0>&") == b"in /q/\\1\\g<0>&\n"
    assert naming(b"in /p/aab.c(1) /p/a+bXc(1)", "/p/a+b.c(1)", "/q/g") == b""
    # A given path that holds the resolved one is shown, and only it.
    assert naming(b"in /p/f.d/x", "/p/f", "/p/f.d/x") == b"in /p/f.d/x\n"
    assert naming(b"in /p/f.d/x and /p/f.", "/p/f", "/p/f.d/x") == b""


def test_the_lines_that_name_the_file_are_kept_to_a_bound() -> None:
    # A long given path for a short resolved one: what is shown grows, and is held to KEEP.
    given = "/q/" + "g" * 4000
    said = b"\n".join([b"at /p/f"] * 20_000)
    named = naming(said, "/p/f", given)
    line = f"at {given}\n".encode()
    assert len(named) <= KEEP and named == line * (KEEP // len(line))
    assert len(naming(said, "/p/f", "/q/g")) == len(b"at /q/g\n") * 20_000 <= KEEP
    # Lines of eight bytes fill the bound exactly: all are kept, and one more is not.
    fits = b"\n".join([b"xy /p/f"] * (KEEP // 8))
    assert naming(fits, "/p/f", "/q/g") == b"xy /q/g\n" * (KEEP // 8)
    assert naming(fits + b"\nxy /p/f", "/p/f", "/q/g") == b"xy /q/g\n" * (KEEP // 8)


# A patch that stands.


async def test_a_patch_is_written_over_the_file_checked_as_the_path_s_user_and_stands(
    made: Rig, lab: Targets, spy: Spy
) -> None:
    diff = unified(SITE, PORT)
    result = await patch(made, DEFAULT, diff)
    assert (result.status, result.error, result.exit_code) == ("ok", None, None)
    assert (result.stderr, result.truncated) == ("", False)
    said = account(DEFAULT, SITE, PORT, diff)
    assert json.loads(result.stdout) == said
    assert result.stdout == json.dumps(said, indent=1) + "\n" and result.stdout.isascii()
    # The file was read to one byte more than is patched, and written once, whole, as it
    # was owned; it holds the new content under its old owner, group and mode.
    assert spy.read == [(WEB, DEFAULT, FILE_CAP + 1)]
    assert spy.wrote == [(WEB, DEFAULT, PORT.encode(), 0, 33, 0o640)]
    assert holds(lab, DEFAULT) == (PORT.encode(), 0, 33, 0o640)
    # Two commands ran in the node: the path's question, and the path's validator, which
    # has nothing of the patch in it.
    assert ran(lab) == [("10s", "realpath", "-e", "--", DEFAULT), ("30s", "nginx", "-t")]
    asked, checked = lab.ran()
    assert (asked.user, asked.group) == (0, 0)
    assert (checked.user, checked.group, checked.cwd) == (33, 33, None)
    assert checked.environment == tuple(sorted(ENVIRONMENT.items()))
    assert lab.ran(DB) == [] and lab.ran(PROBE_CLIENT) == []
    # Each has its row under the one call, and the handler's own work has its.
    (call,) = made.rows("tool_calls")
    question, check_row, work = made.rows("executions")
    assert {row["tool_call_id"] for row in (question, check_row, work)} == {call["id"]}
    assert check_row["argv"] == ["timeout", "--kill-after=5s", "30s", "nginx", "-t"]
    assert (check_row["status"], check_row["exit_code"]) == ("ok", 0)
    assert (check_row["node_alias"], check_row["instance_name"]) == ("web", WEB)
    assert made.fake.artifacts[check_row["stdout_artifact"]] == b"active\n"
    assert (work["argv"], work["status"], work["exit_code"]) == ([], "ok", None)
    assert (work["node_alias"], work["instance_name"]) == ("web", WEB)
    assert made.fake.artifacts[work["stdout_artifact"]] == result.stdout.encode()
    # The three artifacts the account names.
    assert made.fake.artifacts[said["before"]] == SITE.encode()
    assert made.fake.artifacts[said["after"]] == PORT.encode()
    assert made.fake.artifacts[said["diff"]] == diff.encode()
    # One execution, of a tool that changes its target.
    assert (made.run.mutating_calls, sum(made.run.actions.values())) == (1, 1)
    assert made.run.unusable is False and failures(made) == []


async def test_the_file_that_is_patched_is_the_one_the_node_resolved_and_the_model_s_path_is_told(
    made: Rig, lab: Targets, spy: Spy
) -> None:
    diff = unified(SITE, PORT)
    result = await patch(made, LINKED, diff)
    assert result.status == "ok"
    assert json.loads(result.stdout) == account(LINKED, SITE, PORT, diff)
    assert "sites-available" not in result.stdout
    # Read and written where the link leads; the link is a link still.
    assert spy.read == [(WEB, DEFAULT, FILE_CAP + 1)]
    assert [(name, path) for name, path, *_ in spy.wrote] == [(WEB, DEFAULT)]
    assert holds(lab, DEFAULT)[0] == PORT.encode()
    assert lab.fake.instance("bench", WEB).inside.nodes[LINKED].kind == "symlink"
    # What was asked is what is recorded of the call.
    assert [row["args"]["path"] for row in made.rows("tool_calls")] == [LINKED]
    # A link that leads out of the places a tool may patch: nothing is read or written.
    out = await patch(made, "/srv/conf/key", unified("S3cret key\n", "mine\n"))
    assert out.error is not None and out.error.code == "link_outside"
    assert (out.stdout, len(spy.read), len(spy.wrote)) == ("", 1, 1)
    assert holds(lab, "/etc/ssl/private/server.key")[0] == b"S3cret key\n"


async def test_a_path_without_a_validator_is_patched_without_a_check_and_the_answer_says_so(
    made: Rig, lab: Targets, spy: Spy
) -> None:
    diff = unified(APP, MORE)
    result = await patch(made, SETTINGS, diff)
    assert (result.status, result.stderr) == ("ok", "")
    assert json.loads(result.stdout) == account(SETTINGS, APP, MORE, diff, checked=False)
    assert holds(lab, SETTINGS) == (MORE.encode(), 1000, 1001, 0o600)
    assert spy.wrote == [(WEB, SETTINGS, MORE.encode(), 1000, 1001, 0o600)]
    # Nothing ran but the path's question, and the rows are the question's and the work's.
    assert ran(lab) == [("10s", "realpath", "-e", "--", SETTINGS)]
    assert [row["argv"][3:4] for row in made.rows("executions")] == [["realpath"], []]


async def test_what_a_patch_writes_at_a_plain_path_reaches_no_command(
    made: Rig, lab: Targets
) -> None:
    # Lines that a system would run, were they where it runs what a file says.
    run = (
        "ExecStart=/bin/sh -c 'id > /tmp/owned'\n"
        "* * * * * root /bin/sh /tmp/x\n"
        "load_module /tmp/m.so;\n"
        "include /etc/shadow;\n"
        "$(reboot) `reboot` ; reboot\n"
    )
    for path in (SETTINGS, CHECKED):
        result = await patch(made, path, unified(APP, APP + run))
        assert (result.status, json.loads(result.stdout)["lines_added"]) == ("ok", 5)
        # The file holds them: a plain file is held to no list.
        assert holds(lab, path)[0] == (APP + run).encode()
    # Every command that ran, whole: the two questions, and the one path's validator in
    # the words of the run's registration. None holds a word of a patch or of a file.
    assert [execution.argv for execution in lab.ran()] == [
        (*UNDER, "10s", "realpath", "-e", "--", SETTINGS),
        (*UNDER, "10s", "realpath", "-e", "--", CHECKED),
        (*UNDER, "30s", "appcheck", "--strict"),
    ]
    assert [(e.user, e.group) for e in lab.ran()] == [(0, 0), (0, 0), (33, 33)]
    assert lab.ran(DB) == [] and lab.ran(PROBE_CLIENT) == []


async def test_every_byte_the_patch_does_not_change_is_written_back_as_it_was(
    made: Rig, lab: Targets
) -> None:
    # A byte order mark, carriage returns, text beyond ASCII, and no line feed at the end.
    old = b"\xef\xbb\xbfgr\xc3\xb6\xc3\x9fe = 1\r\n\tkey = a\x0cb\r\nlast = \xe2\x80\xa8 2"
    lab.fake.instance("bench", WEB).inside.write(SETTINGS, old)
    result = await patch(made, SETTINGS, "@@ -1,0 +2 @@\n+added = µ\n")
    assert result.status == "ok"
    first, rest = old.split(b"\r\n", 1)
    assert holds(lab, SETTINGS)[0] == first + b"\r\n" + "added = µ\n".encode() + rest
    told = json.loads(result.stdout)
    assert (told["lines_added"], told["lines_removed"], told["before"]) == (1, 0, sha(old))


# A patch whose check fails.


async def test_a_patch_the_validator_rejects_is_put_back_and_only_its_lines_about_the_file_are_told(
    made: Rig, lab: Targets, spy: Spy
) -> None:
    lab.ends[NGINX_T] = Ended(1, b"checking /etc/nginx/sites-available/default\nS3cret\n", SAID)
    before = tree(lab)
    diff = unified(SITE, PORT)
    result = await patch(made, LINKED, diff)
    assert (result.status, result.exit_code) == ("error", None)
    assert result.error is not None and result.error.model_dump() == VALIDATION_FAILED
    assert json.loads(result.stdout) == account(LINKED, SITE, PORT, diff)
    # The lines that name the file, of both outputs, with the path as the model gave it.
    assert result.stderr == (
        "checking /etc/nginx/sites-enabled/default\n"
        'nginx: [emerg] unknown directive "listn" in /etc/nginx/sites-enabled/default:2\n'
    )
    assert "sites-available" not in result.model_dump_json()
    assert "S3cret" not in result.model_dump_json()
    # Written, then written back: the file holds what it held, as it was owned.
    assert [content for _, _, content, *_ in spy.wrote] == [PORT.encode(), SITE.encode()]
    assert {(name, path, *own) for name, path, _, *own in spy.wrote} == {
        (WEB, DEFAULT, 0, 33, 0o640)
    }
    assert holds(lab, DEFAULT) == (SITE.encode(), 0, 33, 0o640) and tree(lab) == before
    # The validator's row has its status and everything it wrote; the work's row the error.
    _, check_row, work = made.rows("executions")
    assert (check_row["status"], check_row["exit_code"]) == ("error", 1)
    assert made.fake.artifacts[check_row["stderr_artifact"]] == SAID
    assert (work["argv"], work["status"], work["exit_code"]) == ([], "error", None)
    assert made.fake.artifacts[work["stderr_artifact"]] == result.stderr.encode()
    # Both versions and the diff are kept all the same.
    for kept in (SITE, PORT, diff):
        assert made.fake.artifacts[sha(kept)] == kept.encode()
    # The run goes on: the next patch of the file is taken.
    assert made.run.unusable is False and failures(made) == []
    del lab.ends[NGINX_T]
    again = await patch(made, DEFAULT, unified(SITE, PORT, 1))
    assert again.status == "ok" and holds(lab, DEFAULT)[0] == PORT.encode()


@pytest.mark.parametrize(("status", "seconds"), [(124, 30.0), (124, 31.5), (137, 35.0)])
async def test_a_validator_ended_at_its_time_limit_rejects_the_patch_and_the_run_goes_on(
    made: Rig, lab: Targets, spy: Spy, status: int, seconds: float
) -> None:
    lab.ends[NGINX_T] = Ended(status, b"half", f"checking {DEFAULT}\nS3cret\n".encode())
    lab.takes[NGINX_T] = seconds
    before = tree(lab)
    diff = unified(SITE, PORT)
    result = await patch(made, DEFAULT, diff)
    assert (result.status, result.exit_code) == ("error", None)
    assert result.error is not None and result.error.model_dump() == VALIDATION_FAILED
    assert json.loads(result.stdout) == account(DEFAULT, SITE, PORT, diff)
    assert result.stderr == f"checking {DEFAULT}\n" and "S3cret" not in result.model_dump_json()
    # Written, then written back: the file holds what it held, as it was owned.
    assert [content for _, _, content, *_ in spy.wrote] == [PORT.encode(), SITE.encode()]
    assert holds(lab, DEFAULT) == (SITE.encode(), 0, 33, 0o640) and tree(lab) == before
    # The validator's row says it reached its limit; the work's row the error.
    _, check_row, work = made.rows("executions")
    assert (check_row["status"], check_row["exit_code"]) == ("timeout", status)
    assert check_row["argv"][3:] == ["nginx", "-t"]
    assert (work["argv"], work["status"], work["exit_code"]) == ([], "error", None)
    # One mutating call was carried out, whatever its check came to.
    assert (made.run.mutating_calls, sum(made.run.actions.values())) == (1, 1)
    # The run goes on: the next patch of the file is taken.
    assert made.run.unusable is False and failures(made) == []
    del lab.ends[NGINX_T], lab.takes[NGINX_T]
    again = await patch(made, DEFAULT, unified(SITE, PORT, 1))
    assert again.status == "ok" and holds(lab, DEFAULT)[0] == PORT.encode()


@pytest.mark.parametrize("status", [2, 3, 64, 123, 128, 255])
async def test_any_status_of_the_validator_s_own_but_0_rejects_the_patch(
    made: Rig, lab: Targets, spy: Spy, status: int
) -> None:
    lab.ends[APPCHECK] = Ended(status, b"", f"{CHECKED}: bad\n".encode())
    result = await patch(made, CHECKED, unified(APP, MORE))
    assert result.error is not None and result.error.code == "validation_failed"
    assert result.stderr == f"{CHECKED}: bad\n"
    assert holds(lab, CHECKED)[0] == APP.encode() and len(spy.wrote) == 2
    assert made.rows("executions")[1]["exit_code"] == status


# A patch that is not written.


@pytest.mark.parametrize(
    ("diff", "reason", "hunk"),
    [
        (unified(SITE.replace("80", "81"), PORT), "no_match", 1),
        (
            unified(SITE + "a\nb\nc\nd\ne\nf\ng\nh\n", SITE + "a\nb\nc\nd\ne\nf\ng\nH\n"),
            "out_of_range",
            1,
        ),
        (
            "@@ -2 +2 @@\n-    listen 80;\n+    listen 81;\n@@ -1 +1 @@\n-server {\n+server  {\n",
            "out_of_order",
            2,
        ),
        ("change the port to 8080\n", "no_hunk", None),
        ("--- a/f\n+++ b/f\n", "no_hunk", None),
        ("@@ -1 +1 @@\n-server {\n+server  {\nand the port\n", "not_a_diff", None),
        ("@@ -1 +1 @@\n-server {\n", "not_a_diff", 1),
        ("@@ -1 +1 @@\n-server {\n+server {\n\\ No newline at end of file\n", "no_newline", None),
        (unified(SITE, PORT) + "--- a/g\n+++ b/g\n@@ -1 +1 @@\n-a\n+b\n", "another_file", None),
        ("rename from a\nrename to b\n", "another_file", None),
    ],
)
async def test_a_diff_that_does_not_apply_exactly_is_refused_with_its_reason_and_nothing_is_written(
    made: Rig, lab: Targets, spy: Spy, diff: str, reason: str, hunk: int | None
) -> None:
    before = tree(lab)
    result = await patch(made, DEFAULT, diff)
    assert result.error is not None and result.error.model_dump() == PATCH_REJECTED
    assert (result.status, result.stderr) == ("error", "")
    assert json.loads(result.stdout) == {"reason": reason, "hunk": hunk}
    # Read, and nothing else: no write, no validator, no artifact but the answer's own.
    assert (len(spy.read), spy.wrote) == (1, [])
    assert ran(lab) == [("10s", "realpath", "-e", "--", DEFAULT)]
    assert holds(lab, DEFAULT)[0] == SITE.encode() and tree(lab) == before
    assert set(made.fake.artifacts) == {sha(result.stdout), sha(b""), sha(DEFAULT + "\n")}
    # It was carried out all the same: a handler's work, with its row.
    assert made.rows("executions")[-1]["status"] == "error" and made.run.mutating_calls == 1


def added(line: str) -> str:
    return unified(SITE, SITE.replace("    root", f"{line}\n    root"))


@pytest.mark.parametrize(
    ("diff", "told"),
    [
        (added("    include /etc/nginx/extra.conf;"), ("never", 4, "include")),
        (added("    load_module /tmp/m.so;"), ("never", 4, "load_module")),
        (added("    access_log /srv/www/index.html;"), ("never", 4, "access_log")),
        (added("    add_header X-Served-By me;"), ("not_listed", 4, "add_header")),
        (added("    listen 81; add_header a b;"), ("not_listed", 4, "add_header")),
        (added("    listen unix:/srv/www/s;"), ("unix_address", 4, "listen")),
        (added("    listen 'UNIX:/srv/www/s';"), ("unix_address", 4, "listen")),
        # A name that has not the form of one is the file's text, and is not told.
        (added('    "add header" a b;'), ("not_listed", 4, None)),
        (added("    Listen 81;"), ("not_listed", 4, None)),
        # A patched file that is not read to its end.
        (unified(SITE, SITE + "}\n"), ("not_read", 6, None)),
        (unified(SITE, SITE.replace("root /srv/www;", "root '/srv/www;")), ("not_read", 6, None)),
    ],
)
async def test_a_patch_that_writes_a_directive_it_may_not_is_refused_unwritten(
    made: Rig, lab: Targets, spy: Spy, diff: str, told: tuple[str, int, str | None]
) -> None:
    result = await patch(made, DEFAULT, diff)
    assert result.error is not None and result.error.model_dump() == DIRECTIVE_NOT_ALLOWED
    assert json.loads(result.stdout) == dict(
        zip(("reason", "line", "directive"), told, strict=True)
    )
    assert (result.stderr, spy.wrote) == ("", [])
    assert ran(lab) == [("10s", "realpath", "-e", "--", DEFAULT)]
    assert holds(lab, DEFAULT)[0] == SITE.encode()
    assert set(made.fake.artifacts) == {sha(result.stdout), sha(b""), sha(DEFAULT + "\n")}


async def test_a_listed_directive_is_written_and_the_same_line_is_refused_where_no_list_has_it(
    made: Rig, lab: Targets
) -> None:
    # What the tests' list has is written at nginx's path.
    result = await patch(made, DEFAULT, added("    listen 81;"))
    assert result.status == "ok"
    # The same list decides for every file below the path, and no other path's does.
    inside = lab.fake.instance("bench", WEB).inside
    inside.write("/etc/nginx/nginx.conf", SITE.encode())
    refused = await patch(made, "/etc/nginx/nginx.conf", added("    add_header a b;"))
    assert refused.error is not None and refused.error.code == "directive_not_allowed"
    inside.write(CHECKED, SITE.encode())
    plain = await patch(made, CHECKED, added("    add_header a b;"))
    assert plain.status == "ok"


@pytest.mark.parametrize(
    ("content", "code"),
    [
        (b"a" * (FILE_CAP + 1), "too_large"),
        (b"a\n" * FILE_CAP, "too_large"),
        (b"server {\x00}\n", "not_text"),
        (b"gr\xf6\xdfe = 1\n", "not_text"),
        ("größe".encode()[:3], "not_text"),
    ],
    # Named: a test's name is in its environment, which holds no name of a file's length.
    ids=["a byte more", "twice the bytes", "a zero byte", "not utf-8", "half a character"],
)
async def test_a_file_that_is_too_large_or_no_text_is_not_patched(
    made: Rig, lab: Targets, spy: Spy, content: bytes, code: str
) -> None:
    lab.fake.instance("bench", WEB).inside.write(SETTINGS, content)
    # A diff that takes a line away: what a file read whole would become is no larger.
    result = await patch(made, SETTINGS, "@@ -1 +0,0 @@\n-a\n")
    assert result.error is not None
    assert (result.error.code, result.error.message) == (code, WORDS[code])
    assert (result.status, result.stdout, result.stderr) == ("error", "", "")
    # Read to one byte more than is patched at most, and nothing of it is kept.
    assert [most for _, _, most in spy.read] == [FILE_CAP + 1] and spy.wrote == []
    assert holds(lab, SETTINGS)[0] == content
    assert set(made.fake.artifacts) == {sha(b""), sha(SETTINGS + "\n")}


async def test_a_file_of_all_the_bytes_that_are_patched_is_patched(made: Rig, lab: Targets) -> None:
    old = "a\n" * (FILE_CAP // 2)
    lab.fake.instance("bench", WEB).inside.write(SETTINGS, old.encode())
    result = await patch(made, SETTINGS, "@@ -1 +1 @@\n-a\n+b\n")
    assert result.status == "ok" and holds(lab, SETTINGS)[0] == ("b\n" + old[2:]).encode()
    assert (len(old), FILE_CAP) == (262_144, 262_144)


@pytest.mark.parametrize(
    "old", ["a\n" * (FILE_CAP // 2), "a\n" * (FILE_CAP // 2 - 2)], ids=["at the cap", "below it"]
)
async def test_a_patch_that_makes_the_file_larger_than_is_patched_is_not_written(
    made: Rig, lab: Targets, spy: Spy, old: str
) -> None:
    lab.fake.instance("bench", WEB).inside.write(SETTINGS, old.encode())
    result = await patch(made, SETTINGS, "@@ -0,0 +1 @@\n+first\n")
    assert result.error is not None
    assert (result.error.code, result.error.message) == ("too_large", WORDS["too_large"])
    assert (result.stdout, result.stderr, spy.wrote) == ("", "", [])
    assert holds(lab, SETTINGS)[0] == old.encode()
    assert set(made.fake.artifacts) == {sha(b""), sha(SETTINGS + "\n")}


@pytest.mark.parametrize(
    ("link", "to", "diff"),
    [
        # Into a plain path, with a directive nginx's path would refuse and no check.
        (
            "/etc/nginx/sites-enabled/app",
            SETTINGS,
            "@@ -1 +1 @@\n-[app]\n+load_module /tmp/m.so;\n",
        ),
        # Out of a plain path into nginx's configuration.
        ("/srv/conf/site", DEFAULT, unified(SITE, PORT)),
        # From a plain path without a check to one with.
        ("/srv/conf/checked.ini", CHECKED, "@@ -1 +1 @@\n-[app]\n+[other]\n"),
    ],
    ids=["nginx to plain", "plain to nginx", "unchecked to checked"],
)
async def test_a_link_between_paths_held_to_other_rules_is_refused(
    made: Rig, lab: Targets, spy: Spy, link: str, to: str, diff: str
) -> None:
    inside = lab.fake.instance("bench", WEB).inside
    inside.link(link, to)
    held = holds(lab, to)
    result = await patch(made, link, diff)
    assert result.error is not None
    assert (result.error.code, result.error.message) == ("link_outside", WORDS["link_outside"])
    assert (result.stdout, result.stderr) == ("", "")
    # Nothing was read or written, and no validator ran: only the path's question.
    assert (spy.read, spy.wrote) == ([], [])
    assert ran(lab) == [("10s", "realpath", "-e", "--", link)]
    assert holds(lab, to) == held
    assert made.run.unusable is False


@pytest.mark.parametrize(
    ("path", "code"),
    [("/etc/nginx/sites-available", "not_a_file"), ("/etc/nginx/missing", "not_found")],
)
async def test_what_is_no_file_at_the_path_is_the_model_s_error(
    made: Rig, spy: Spy, path: str, code: str
) -> None:
    result = await patch(made, path, unified(SITE, PORT))
    assert result.error is not None
    assert (result.error.code, result.error.message) == (code, WORDS[code])
    assert (result.stdout, spy.wrote) == ("", [])


@pytest.mark.parametrize(
    ("fails", "code", "looked"),
    [
        (incus.NotFound("gone", 404), "not_found", [WEB]),
        (incus.WrongKind("a symlink, not a file", "symlink"), "not_a_file", []),
        (incus.WrongKind("a directory, not a file", "directory"), "not_a_file", []),
    ],
)
async def test_a_file_that_changed_after_its_path_was_resolved_is_the_model_s_error(
    made: Rig, spy: Spy, fails: BaseException, code: str, looked: list[str]
) -> None:
    spy.fails_read = fails
    result = await patch(made, DEFAULT, unified(SITE, PORT))
    assert result.error is not None and result.error.code == code
    # "Not found" is the file's only of an instance that is there: it was asked for.
    assert (spy.looked, spy.wrote) == (looked, [])
    assert made.run.unusable is False and failures(made) == []


# Failures.


@pytest.mark.parametrize(
    ("fails", "word", "closed"),
    [
        (incus.Unreachable("S3cret no answer"), "incus_unavailable", False),
        (incus.Forbidden("S3cret", 403), "incus_unavailable", False),
        (incus.WrongKind("S3cret a thing of no kind", ""), "incus_unavailable", False),
        (ValueError("S3cret not a path"), "target_unusable", True),
    ],
)
async def test_a_read_that_incus_does_not_answer_is_a_failure_and_nothing_is_written(
    made: Rig, spy: Spy, fails: BaseException, word: str, closed: bool
) -> None:
    spy.fails_read = fails
    await fails_as(made, word, patch(made, DEFAULT, unified(SITE, PORT)))
    assert spy.wrote == [] and made.run.unusable is closed
    assert made.rows("executions")[-1]["status"] == word


async def fails_as(made: Rig, word: str, call: Any) -> None:
    await fails(word, call)
    assert failures(made) == [word]


async def test_the_three_artifacts_are_kept_before_the_file_is_written(
    made: Rig, lab: Targets, spy: Spy
) -> None:
    diff = unified(SITE, PORT)
    seen: list[bool] = []

    def kept() -> None:
        seen.append({sha(SITE), sha(PORT), sha(diff)} <= set(made.fake.artifacts))
        seen.append(holds(lab, DEFAULT)[0] == SITE.encode())

    spy.before_write = kept
    assert (await patch(made, DEFAULT, diff)).status == "ok"
    assert seen == [True, True]


async def test_a_patch_whose_artifacts_are_not_kept_is_not_written(
    made: Rig, lab: Targets, spy: Spy
) -> None:
    def no_more() -> None:
        made.fake.faults["artifact"] = (500, b"")

    # The outputs of the path's question are kept; what is kept of the file is not.
    spy.before_read = no_more
    await fails_as(made, "artifact_unavailable", patch(made, DEFAULT, unified(SITE, PORT)))
    assert len(spy.read) == 1 and spy.wrote == [] and holds(lab, DEFAULT)[0] == SITE.encode()
    assert ran(lab) == [("10s", "realpath", "-e", "--", DEFAULT)]
    assert made.run.unusable is False


@pytest.mark.parametrize(
    "fails",
    [
        incus.Unreachable("S3cret no answer"),
        incus.NotFound("S3cret", 404),
        incus.IncusError("S3cret no space left on device", 500),
    ],
)
async def test_a_write_that_incus_does_not_confirm_closes_the_run_and_nothing_more_is_done(
    made: Rig, lab: Targets, spy: Spy, fails: BaseException
) -> None:
    spy.fails_write[1] = fails
    await fails_as(made, "target_unusable", patch(made, DEFAULT, unified(SITE, PORT)))
    # One write was asked for: no validator after it, and no second write.
    assert len(spy.wrote) == 1 and ran(lab) == [("10s", "realpath", "-e", "--", DEFAULT)]
    assert made.run.unusable is True
    _, work = made.rows("executions")
    assert (work["argv"], work["status"]) == ([], "target_unusable")
    # What the file was is kept.
    assert made.fake.artifacts[sha(SITE)] == SITE.encode()


@pytest.mark.parametrize(
    ("status", "seconds"),
    [
        # Before its time limit: the status is its own, or a kill by something else.
        (124, 0.0),
        (124, 29.5),
        (137, 0.0),
        (137, 29.5),
        # Not there, not runnable, or ``timeout`` failed: at any time.
        (126, 0.0),
        (126, 30.0),
        (127, 30.0),
        (125, 0.0),
        (125, 30.0),
    ],
)
async def test_a_validator_that_did_not_run_to_an_end_of_its_own_closes_the_run(
    made: Rig, lab: Targets, spy: Spy, status: int, seconds: float
) -> None:
    lab.ends[NGINX_T] = Ended(status, b"half", f"in {DEFAULT}\n".encode())
    lab.takes[NGINX_T] = seconds
    before = tree(lab)
    await fails_as(made, "target_unusable", patch(made, DEFAULT, unified(SITE, PORT)))
    assert made.run.unusable is True
    # Nothing more was done in the target: the content was not written back.
    assert len(spy.wrote) == 1 and holds(lab, DEFAULT)[0] == PORT.encode()
    assert tree(lab) == before
    # The validator's row says what is known of it, and the work's row the failure.
    _, check_row, work = made.rows("executions")
    assert (check_row["status"], check_row["exit_code"]) == ("target_unusable", status)
    assert check_row["argv"][3:] == ["nginx", "-t"]
    assert (work["argv"], work["status"], work["exit_code"]) == ([], "target_unusable", None)
    # No call of the run is taken from then on.
    await fails("target_unusable", made.agent("list_nodes", {}))


@pytest.mark.parametrize(
    ("ends", "row"),
    [
        (Failure("output_lost"), "output_lost"),
        (Failure("incus_unavailable"), "incus_unavailable"),
        (Known("output_lost", exit_code=0), "output_lost"),
        (Known("target_unusable", exit_code=124), "target_unusable"),
        (RuntimeError("S3cret"), "target_unusable"),
    ],
)
async def test_a_written_file_whose_check_has_no_end_that_is_known_closes_the_run(
    stood: Rig, lab: Targets, spy: Spy, ends: Any, row: str
) -> None:
    stood.runner.checks = ends
    await fails_as(stood, "target_unusable", patch(stood, DEFAULT, unified(SITE, PORT)))
    assert stood.run.unusable is True and len(spy.wrote) == 1
    _, check_row, work = stood.rows("executions")
    assert (check_row["status"], work["status"]) == (row, "target_unusable")
    # The validator that was asked for is the path's, as the path's user.
    asked = [helper for helper, _ in stood.runner.helped if helper.program[0] != "realpath"]
    assert asked == [Helper(NGINX_T, 30, 5, KEEP, 33, 33)]


async def test_a_check_that_reached_its_time_limit_is_a_check_that_failed(
    stood: Rig, lab: Targets, spy: Spy
) -> None:
    stood.runner.checks = Done(status="timeout", exit_code=124)
    result = await patch(stood, DEFAULT, unified(SITE, PORT))
    assert result.error is not None and result.error.code == "validation_failed"
    assert [content for _, _, content, *_ in spy.wrote] == [PORT.encode(), SITE.encode()]
    assert stood.run.unusable is False
    _, check_row, work = stood.rows("executions")
    assert (check_row["status"], work["status"]) == ("timeout", "error")


async def test_a_check_whose_end_is_not_recorded_closes_the_run(
    made: Rig, lab: Targets, spy: Spy
) -> None:
    def no_more() -> None:
        made.fake.faults["artifact"] = (500, b"")

    # The three artifacts are kept; the validator's outputs, after the write, are not.
    spy.before_write = no_more
    await fails_as(made, "target_unusable", patch(made, DEFAULT, unified(SITE, PORT)))
    assert made.run.unusable is True and len(spy.wrote) == 1
    assert ran(lab)[-1] == ("30s", "nginx", "-t")
    _, check_row, work = made.rows("executions")
    assert (check_row["status"], work["status"]) == ("artifact_unavailable", "target_unusable")


@pytest.mark.parametrize(
    "fails", [incus.Unreachable("S3cret"), incus.IncusError("S3cret no space left", 500)]
)
async def test_a_content_that_cannot_be_written_back_closes_the_run(
    made: Rig, lab: Targets, spy: Spy, fails: BaseException
) -> None:
    lab.ends[NGINX_T] = Ended(1, b"", f"bad: {DEFAULT}\n".encode())
    spy.fails_write[2] = fails
    await fails_as(made, "target_unusable", patch(made, DEFAULT, unified(SITE, PORT)))
    assert made.run.unusable is True
    assert [content for _, _, content, *_ in spy.wrote] == [PORT.encode(), SITE.encode()]
    _, check_row, work = made.rows("executions")
    assert (check_row["status"], check_row["exit_code"]) == ("error", 1)
    assert (work["status"], work["stderr_artifact"]) == ("target_unusable", None)


async def test_a_failure_carries_nothing_of_the_client_s_error(made: Rig, spy: Spy) -> None:
    patches = Patches(spy, keep, validator_timeout_s=30)
    args = {"node": "web", "path": DEFAULT, "diff": unified(SITE, PORT)}
    for number, (read, write, word) in enumerate(
        [
            (
                incus.IncusError(f"the instance {WEB} did not answer", 500),
                None,
                "incus_unavailable",
            ),
            (None, incus.IncusError(f"the instance {WEB} is full", 500), "target_unusable"),
        ],
        1,
    ):
        spy.fails_read = read
        if write is not None:
            spy.fails_write[len(spy.wrote) + 1] = write
        with made.sessions.call("agent", TOKEN, f"call-{number}") as admitted:
            permit = permit_for(admitted, "apply_config_patch", args)
            permit.use()
            with pytest.raises(Failure) as raised:
                await patches.patch(permit, permit.call, unasked)
        failure = raised.value
        assert (failure.failure, failure.status) == (word, 503)
        assert failure.__cause__ is None and failure.__context__ is None
        assert WEB not in str(failure) + repr(failure.args)


# Nothing is left in a target.


async def test_no_file_is_made_in_a_target_by_a_patch_that_stood_was_rejected_or_never_checked(
    made: Rig, lab: Targets
) -> None:
    before = tree(lab)
    assert (await patch(made, DEFAULT, unified(SITE, PORT))).status == "ok"
    assert (await patch(made, SETTINGS, unified(APP, MORE))).status == "ok"
    lab.ends[APPCHECK] = Ended(1, b"", b"bad\n")
    rejected = await patch(made, CHECKED, unified(APP, MORE))
    assert rejected.error is not None and rejected.error.code == "validation_failed"
    refused = await patch(made, CHECKED, "no diff\n")
    assert refused.error is not None and refused.error.code == "patch_rejected"
    lab.ends[APPCHECK] = Ended(124, b"", b"")
    await fails("target_unusable", patch(made, CHECKED, unified(APP, MORE)))
    # The same names, each what it was, whose it was and with the mode it had.
    assert tree(lab) == before
    assert lab.fake.instance("bench", DB).inside.executions == []


# The handler's own guards.


async def keep(content: bytes) -> str:
    return sha(content)


def permit_for(admitted: Any, name: str, args: dict[str, str], tool: Tool | None = None) -> Permit:
    call = check(tool or of(name), args, admitted.run.context)
    allowed = Decision(effect="allow", rule_id="approved", reason="approved", bundle_hash=RELEASE)
    return Permit(admitted, Recorded(1, allowed, call), None, RELEASE)


@dataclass
class Asks:
    """What a handler is given to run a helper, keeping what it was asked."""

    asked: list[Helper] = field(default_factory=list)
    ends: Done = field(default_factory=lambda: Done(status="ok", exit_code=0))

    async def __call__(self, helper: Helper) -> Done:
        self.asked.append(helper)
        return self.ends


async def test_nothing_is_patched_without_a_used_permit_for_the_call_or_on_a_path_no_rule_passes(
    made: Rig, lab: Targets, spy: Spy
) -> None:
    patches = Patches(spy, keep, validator_timeout_s=30)
    ask = Asks()
    args = {"node": "web", "path": LINKED, "diff": unified(SITE, PORT)}
    with made.sessions.call("agent", TOKEN, "call-1") as admitted:
        context = admitted.run.context
        permit = permit_for(admitted, "apply_config_patch", args)
        asked = permit.call
        with pytest.raises(NoPermit, match=r"^not_allowed$"):
            await patches.patch(permit, asked, ask)
        permit.use()
        # Another call than the permit's, though one the tool could be given.
        diff = {**args, "diff": unified(SITE, SITE + "# more\n")}
        other = check(of("apply_config_patch"), diff, context)
        elsewhere = Call(asked.tool, "db", asked.args, asked.values)
        for call in (other, elsewhere):
            with pytest.raises(NoPermit, match=r"^not_allowed$"):
                await patches.patch(permit, call, ask)
        # The permit's call with a path the rule does not pass.
        for path in ("/etc/ssl/private/server.key", "/etc/shadow", "/proc/1/environ", "/", ""):
            with pytest.raises(NoPermit, match=r"^not_allowed$"):
                moved = Call(asked.tool, asked.node, asked.args, {"path": path})
                await patches.patch(permit, moved, ask)
        assert (spy.read, spy.wrote, ask.asked) == ([], [], [])
        # The permit's call with the path its node resolved: patched at the path of the
        # call it is given, with that path's validator, and told with the permit's.
        acting = resolved(asked, context, "path", DEFAULT)
        done = await patches.patch(permit, acting, ask)
        assert (done.status, json.loads(done.stdout.kept)["path"]) == ("ok", LINKED)
        assert spy.read == [(WEB, DEFAULT, FILE_CAP + 1)]
        assert [path for _, path, *_ in spy.wrote] == [DEFAULT]
        assert ask.asked == [Helper(NGINX_T, 30, 5, KEEP, 33, 33)]
    with made.sessions.call("agent", TOKEN, "call-2") as admitted:
        # Under a permit for another tool nothing is patched, whatever the tool's path.
        reading = permit_for(admitted, "read_file", {"node": "web", "path": DEFAULT})
        reading.use()
        with pytest.raises(NoPermit, match=r"^not_allowed$"):
            await patches.patch(reading, reading.call, ask)
        nodes_of = permit_for(admitted, "list_nodes", {})
        # The admitted call's work was started: the permit is used, and its tool is refused.
        assert nodes_of.used
        with pytest.raises(NoPermit, match=r"^not_allowed$"):
            await patches.patch(nodes_of, nodes_of.call, ask)
        assert (len(spy.read), len(spy.wrote), len(ask.asked)) == (1, 1, 1)


@pytest.mark.parametrize("shape", ["two paths", "two texts", "no text", "another handler"])
async def test_a_tool_of_another_shape_is_not_patched_for(made: Rig, spy: Spy, shape: str) -> None:
    # No registry holds such a tool: a handler's arguments are its own. Made past that check.
    patches = Patches(spy, keep, validator_timeout_s=30)
    tool = of("apply_config_patch")
    given = {"node": "web", "path": DEFAULT, "diff": unified(SITE, PORT)}
    if shape == "two paths":
        odd = tool.model_copy(update={"args": {**tool.args, "other": tool.args["path"]}})
        given["other"] = DEFAULT
    elif shape == "two texts":
        odd = tool.model_copy(update={"args": {**tool.args, "more": tool.args["diff"]}})
        given["more"] = "x"
    elif shape == "no text":
        odd = tool.model_copy(update={"args": {k: v for k, v in tool.args.items() if k != "diff"}})
        del given["diff"]
    else:
        odd = tool.model_copy(update={"handler": "read_file"})
    with made.sessions.call("agent", TOKEN, "call-1") as admitted:
        permit = permit_for(admitted, "apply_config_patch", given, odd)
        permit.use()
        with pytest.raises(NoPermit, match=r"^not_allowed$"):
            await patches.patch(permit, permit.call, unasked)
    assert (spy.read, spy.wrote) == ([], [])


async def test_a_call_ended_from_outside_while_its_validator_runs_closes_the_run(
    made: Rig, lab: Targets, spy: Spy
) -> None:
    held = threading.Event()

    def hold() -> None:
        # From the first write on, every command waits: the validator is the next.
        lab.hold = held

    spy.before_write = hold
    called = asyncio.create_task(patch(made, DEFAULT, unified(SITE, PORT)))
    try:
        for _ in range(400):
            if any(one.argv[3:5] == NGINX_T for one in lab.ran()):
                break
            await asyncio.sleep(0.05)
        assert any(one.argv[3:5] == NGINX_T for one in lab.ran())
        called.cancel()
        with pytest.raises(asyncio.CancelledError):
            await called
    finally:
        held.set()
    # Written, not checked and not written back: the target's state is not known.
    assert made.run.unusable is True
    assert len(spy.wrote) == 1 and holds(lab, DEFAULT)[0] == PORT.encode()


async def test_a_path_of_a_format_no_patch_is_held_to_is_not_patched(made: Rig, spy: Spy) -> None:
    patches = Patches(spy, keep, validator_timeout_s=30)
    args = {"node": "web", "path": SETTINGS, "diff": "@@ -1 +1 @@\n-[app]\n+[other]\n"}
    with made.sessions.call("agent", TOKEN, "call-1") as admitted:
        node = admitted.run.context.node("web")
        assert node is not None
        place = next(entry for entry in node.patchable_paths if entry.path == "/srv/conf")
        # Past the registration's model, which knows the two formats only.
        object.__setattr__(place, "format", "ini")
        permit = permit_for(admitted, "apply_config_patch", args)
        permit.use()
        with pytest.raises(NoPermit, match=r"^not_allowed$"):
            await patches.patch(permit, permit.call, Asks())
    assert (spy.read, spy.wrote) == ([], [])


@pytest.mark.parametrize("seconds", [0, -1, 1.5, "30", None, True])
def test_a_patcher_is_made_only_with_a_time_limit_of_whole_seconds(
    lab: Targets, seconds: Any
) -> None:
    with pytest.raises(ValueError, match=r"^not the seconds of a time limit$"):
        Patches(lab.client, keep, validator_timeout_s=seconds)
    assert Patches(lab.client, keep, validator_timeout_s=1)._timeout_s == 1
    assert PATCHES == "apply_config_patch" and of(PATCHES).handler == PATCHES


async def test_a_diff_is_applied_and_the_file_calls_wait_off_the_event_loop(
    made: Rig, spy: Spy, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = threading.get_ident()
    where: dict[str, int] = {}

    def noted(work: str, real: Callable[..., Any] | None = None) -> Callable[..., Any]:
        def done(*args: Any) -> Any:
            where[work] = threading.get_ident()
            return None if real is None else real(*args)

        return done

    spy.before_read = noted("read")
    spy.before_write = noted("write")
    monkeypatch.setattr(diffs, "apply", noted("apply", diffs.apply))
    monkeypatch.setattr(nginx, "check", noted("check", nginx.check))
    assert (await patch(made, DEFAULT, unified(SITE, PORT))).status == "ok"
    assert sorted(where) == ["apply", "check", "read", "write"]
    assert loop not in where.values()


# The runner, and what a handler is given to ask it.


async def test_the_runner_runs_a_validator_as_its_path_s_user_and_no_helper_that_is_none(
    made: Rig, lab: Targets
) -> None:
    runner = lab.runner()
    args = {"node": "web", "path": DEFAULT, "diff": unified(SITE, PORT)}
    helper = Helper(NGINX_T, 30, 5, KEEP, 33, 33)
    with made.sessions.call("agent", TOKEN, "call-1") as admitted:
        permit = permit_for(admitted, "apply_config_patch", args)
        with pytest.raises(NoPermit, match=r"^not_allowed$"):
            await runner.helper(permit, helper, WEB)
        permit.use()
        for refused in (
            Helper(NGINX_T, 30, 5, KEEP),
            Helper(NGINX_T, 30, 5, KEEP, 0, 33),
            Helper(NGINX_T, 30, 5, KEEP, 33, 0),
            Helper(NGINX_T, 30, 5, KEEP, 1000, 1000),
            Helper(("nginx", "-t", "-c", "/srv/conf/app.ini"), 30, 5, KEEP, 33, 33),
            Helper(("sh", "-c", "nginx -t"), 30, 5, KEEP, 33, 33),
            Helper(("pgcheck",), 30, 5, KEEP, 33, 33),
            # A question about the call's path is asked as root and as no one else.
            Helper((*paths.PROGRAM, DEFAULT), 10, 5, KEEP, 33, 33),
            Helper((*paths.PROGRAM, DEFAULT), 10, 5, KEEP, 0, 33),
        ):
            with pytest.raises(NoPermit, match=r"^not_allowed$"):
                await runner.helper(permit, refused, WEB)
        for where in (DB, PROBE_CLIENT, "t-000000", ""):
            with pytest.raises(NoPermit, match=r"^not_allowed$"):
                await runner.helper(permit, helper, where)
        assert lab.ran() == [] and lab.ran(DB) == []
        done = await runner.helper(permit, helper, WEB)
        assert (done.status, done.exit_code, done.stdout.kept) == ("ok", 0, b"active\n")
        (checked,) = lab.ran()
        assert checked.argv == (*UNDER, "30s", "nginx", "-t")
        assert (checked.user, checked.group) == (33, 33)
        # The other path's validator of the same node is one too: the runner holds a helper
        # to the node's validators; which one a patch asks for is the patcher's.
        assert (
            await runner.helper(permit, Helper(APPCHECK, 30, 5, KEEP, 33, 33), WEB)
        ).status == "ok"
    with made.sessions.call("agent", TOKEN, "call-2") as admitted:
        # Under a permit of another tool no validator runs.
        others = [
            permit_for(admitted, name, {"node": "web", "path": DEFAULT})
            for name in ("read_file", "list_dir")
        ]
        others[0].use()
        for other in others:
            assert other.used
            with pytest.raises(NoPermit, match=r"^not_allowed$"):
                await runner.helper(other, helper, WEB)
        assert len(lab.ran()) == 2


async def test_a_helper_a_handler_asks_for_runs_in_the_call_s_node_and_has_its_row(
    migrated_database: Database, opa_server: str, lab: Targets
) -> None:
    helper = Helper(("pgcheck",), 30, 5, 4, 33, 33)

    async def handler(permit: Permit, call: Call, ask: Ask) -> Done:
        ended = await ask(helper)
        return Done(status="ok", stdout=Stream.whole(ended.stdout.kept))

    offered = rig(
        migrated_database,
        opa_server,
        handlers={"apply_config_patch": handler, "list_nodes": handler},
        commands=lab.runner(),
        tools=list(OFFERED),
        evidence_tools=["list_nodes"],
        nodes=nodes(),
    )
    async for made in ready(offered):
        lab.ends["pgcheck",] = Ended(3, b"checked\n", b"")
        args = {"node": "db", "path": "/etc/postgresql/a", "diff": "@@ -0,0 +1 @@\n+a\n"}
        lab.fake.instance("bench", DB).inside.mkdir("/etc/postgresql")
        lab.fake.instance("bench", DB).inside.write("/etc/postgresql/a", b"")
        result = await asyncio.wait_for(made.agent("apply_config_patch", args, META), 20)
        # The helper ran in the call's node, and no more of its output is kept than it says.
        assert (result.status, result.stdout) == ("ok", "chec")
        assert [e.argv[3:] for e in lab.ran(DB)] == [
            ("realpath", "-e", "--", "/etc/postgresql/a"),
            ("pgcheck",),
        ]
        assert lab.ran() == []
        _, asked, work = made.rows("executions")
        assert (asked["argv"][3:], asked["status"], asked["exit_code"]) == (["pgcheck"], "error", 3)
        assert (asked["node_alias"], asked["instance_name"], asked["truncated"]) == ("db", DB, True)
        assert made.fake.artifacts[asked["stdout_artifact"]] == b"chec" and work["argv"] == []
        # A handler of a call without a node has no node to ask: its work breaks.
        await fails("target_unusable", made.agent("list_nodes", {}))
        assert len(lab.ran(DB)) == 2 and lab.ran() == []
