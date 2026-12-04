"""The executor's entry point: what the service is built from, and what it cannot start without."""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import json
import logging
import re
import shutil
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import potka_core.endpoints
import potka_core.principals
import potka_db.connection
import pytest
import yaml
from potka_core.ids import new_id
from potka_executor import main as entry
from potka_executor.main import build, main
from potka_executor.opa import Opa
from potka_testing.executor import PASSWORD, host_files, principals_file
from potka_testing.orchestrator import FakeOrchestrator
from potka_testing.registrations import REGISTRY
from potka_tools.registry import Registry

pytestmark = pytest.mark.anyio
NOWHERE = "http://127.0.0.1:1"
"""An address at which nothing listens."""


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A host's files as the executor reads them, with nothing behind what they name."""
    host_files(tmp_path, opa_url=NOWHERE)
    principals_file(tmp_path, orchestrator=str(tmp_path / "orch.sock"))
    monkeypatch.setattr(potka_core.principals, "PATH", tmp_path / "principals.json")
    monkeypatch.setattr(potka_core.endpoints, "PATH", tmp_path / "endpoints.toml")
    monkeypatch.setattr(potka_db.connection, "PASSWORD_DIR", tmp_path / "postgres")
    monkeypatch.setattr(entry, "setup_logging", lambda service: None)
    return tmp_path


def settings(host: Path, **values: Any) -> None:
    """Give the executor a settings file with VALUES."""
    (host / "settings.json").write_text(json.dumps(values), encoding="utf-8")
    principals_file(host, orchestrator=str(host / "orch.sock"), config=host / "settings.json")


def endpoints(old: str, new: str) -> Callable[[Path], None]:
    """A change of one place in ``endpoints.toml``."""

    def change(host: Path) -> None:
        text = (host / "endpoints.toml").read_text(encoding="utf-8")
        assert text.count(old) == 1, old
        (host / "endpoints.toml").write_text(text.replace(old, new), encoding="utf-8")

    return change


def without(table: str) -> Callable[[Path], None]:
    """``endpoints.toml`` without TABLE and the tables below it."""

    def change(host: Path) -> None:
        kept, dropping = [], False
        for line in (host / "endpoints.toml").read_text(encoding="utf-8").splitlines():
            if line.startswith("["):
                dropping = line in (f"[{table}]", f"[{table}.roles]")
            if not dropping:
                kept.append(line)
        (host / "endpoints.toml").write_text("\n".join(kept) + "\n", encoding="utf-8")

    return change


def principals(change: Callable[[dict[str, Any]], None]) -> Callable[[Path], None]:
    """A change of ``principals.json``."""

    def changed(host: Path) -> None:
        data = json.loads((host / "principals.json").read_text(encoding="utf-8"))
        change(data)
        (host / "principals.json").write_text(json.dumps(data), encoding="utf-8")

    return changed


def no_socket(data: dict[str, Any]) -> None:
    data["sockets"] = [s for s in data["sockets"] if (s["service"], s["name"]) != ("orch", "svc")]


def one_socket(data: dict[str, Any]) -> None:
    data["sockets"] = [s for s in data["sockets"] if (s["service"], s["name"]) != ("exec", "agent")]


def third_socket(data: dict[str, Any]) -> None:
    more = next(s for s in data["sockets"] if (s["service"], s["name"]) == ("exec", "api"))
    third = {**more, "name": "more", "fd_name": "more", "path": more["path"] + ".more"}
    data["sockets"].append(third)


def no_service(data: dict[str, Any]) -> None:
    data["services"] = [s for s in data["services"] if s["name"] != "exec"]
    data["sockets"] = [s for s in data["sockets"] if s["service"] != "exec"]


CASES: dict[str, tuple[Callable[[Path], object], str]] = {
    "no principals": (
        lambda host: (host / "principals.json").unlink(),
        r"^\[Errno 2\] No such file or directory: '[^']*/principals\.json'$",
    ),
    "principals that are none": (
        lambda host: (host / "principals.json").write_text("{}"),
        r"validation errors? for Principals",
    ),
    "no such service": (principals(no_service), r"^no service exec in principals\.json$"),
    "one socket": (principals(one_socket), r"^principals\.json gives the service other sockets"),
    "a third socket": (
        principals(third_socket),
        r"^principals\.json gives the service other sockets",
    ),
    "no socket of the orchestrator": (
        principals(no_socket),
        r"^no socket orch/svc in principals\.json$",
    ),
    "no endpoints": (
        lambda host: (host / "endpoints.toml").unlink(),
        r"^\[Errno 2\] No such file or directory: '[^']*/endpoints\.toml'$",
    ),
    "no policy engine": (without("opa"), r"^the endpoints name no policy engine with a decision"),
    "no decision path": (
        endpoints('decision_path = "potka/action/decision"\n', ""),
        r"^the endpoints name no policy engine with a decision path$",
    ),
    "a decision path that is a request's path": (
        endpoints('"potka/action/decision"', '"/v1/data/potka/action/decision"'),
        r"^the decision path is lowercase words joined by slashes, two at least$",
    ),
    "a policy engine with a path": (
        endpoints(f'url = "{NOWHERE}"', f'url = "{NOWHERE}/v1"'),
        r"^the policy engine's address is",
    ),
    "no incus": (without("incus"), r"^endpoints\.toml has no incus section$"),
    "no telemetry": (without("telemetry"), r"^endpoints\.toml has no telemetry section$"),
    "no project for the targets": (
        endpoints('projects = ["bench", "build"]', 'projects = ["build"]'),
        r"^not a project of the platform: 'bench'$",
    ),
    "no certificate": (
        lambda host: shutil.rmtree(host / "incus" / "potka-exec"),
        r"^\[Errno 2\] No such file or directory$",
    ),
    "a certificate that is none": (
        lambda host: (host / "incus" / "potka-exec" / "client.crt").write_text("no certificate"),
        r"^\[SSL\] PEM lib \(",
    ),
    "no database": (without("postgres"), r"^endpoints\.toml has no postgres section$"),
    "no database role": (
        endpoints('exec = "potka_exec"\n', ""),
        r"^the service exec has no database role in endpoints\.toml$",
    ),
    "no password": (
        lambda host: (host / "postgres" / "potka_exec").unlink(),
        r"^the secret potka_exec cannot be read: FileNotFoundError$",
    ),
    "an empty password": (
        lambda host: (host / "postgres" / "potka_exec").write_text("\n"),
        r"^the secret potka_exec is empty$",
    ),
    "no settings file": (
        lambda host: principals_file(host, config=host / "settings.json"),
        r"settings\.json: \[Errno 2\] No such file or directory: '[^']*/settings\.json'$",
    ),
    "a setting it has not": (
        lambda host: settings(host, artifact_cap=1),
        r"settings\.json: 1 validation error for ExecutorSettings\nartifact_cap\n +Extra inputs",
    ),
    "a setting out of its bounds": (
        lambda host: settings(host, command_threads=0),
        r"settings\.json: 1 validation error for ExecutorSettings\ncommand_threads\n +Input should",
    ),
    "a bundle's directory that is no absolute path": (
        lambda host: settings(host, bundle_dir="policy"),
        r"settings\.json: 1 validation error for ExecutorSettings\n +Value error, bundle_dir is",
    ),
    "an artifact cap below what a tool shows": (
        lambda host: settings(host, artifact_cap_bytes=65535),
        r"^artifact_cap_bytes is below the most bytes a tool of the registry shows$",
    ),
}


@pytest.mark.parametrize("case", sorted(CASES))
def test_what_the_service_cannot_start_without_ends_it_with_one_line(
    host: Path, caplog: pytest.LogCaptureFixture, case: str
) -> None:
    spoil, why = CASES[case]
    spoil(host)
    with caplog.at_level(logging.DEBUG):
        assert main() == 1
    (record,) = caplog.records
    assert (record.name, record.levelname) == ("potka.exec", "ERROR")
    assert record.msg == "%s cannot start: %s" and isinstance(record.args, tuple)
    service, said = record.args
    # The line holds the error's words as text, and no error.
    assert service == "exec" and isinstance(said, str)
    assert re.search(why, said), said
    assert PASSWORD not in caplog.text and record.exc_info is None


def test_the_release_asks_for_the_facilities_whose_sections_the_start_reads() -> None:
    manifest = Path(__file__).resolve().parents[2] / "platform-manifest.yaml"
    asked = yaml.safe_load(manifest.read_text(encoding="utf-8"))["requires"]
    # A facility's section is in endpoints.toml only when the release asks for the facility.
    assert {"postgres", "incus", "telemetry", "opa"} <= set(asked)
    assert len(asked) == len(set(asked))


def test_the_service_is_built_from_a_host_s_files(host: Path) -> None:
    built = build()
    assert len(built.executor.boot) == len(new_id())
    assert built.threads._max_workers == 32
    assert str(built.orchestrator.base_url).startswith("http://")
    # What is closed at the stop: the policy engine's client, Incus's, the database's.
    closed = [(type(close.__self__).__name__, close.__name__) for close in built.closing]  # type: ignore[attr-defined]
    assert closed == [("Opa", "close"), ("Incus", "close"), ("Engine", "dispose")]
    # The handlers it carries out; a file is read through that Incus client, in the threads.
    carried: Any = built.executor._pipeline._handlers
    assert sorted(carried) == [
        "apply_config_patch",
        "list_nodes",
        "query_logs",
        "query_metrics",
        "read_file",
    ]
    files = carried["read_file"].__self__
    assert files._client is built.closing[1].__self__  # type: ignore[attr-defined]
    assert files._threads is built.threads
    # A file is patched through the same client, in the same threads, and what is kept of
    # it is sent to the orchestrator the pipeline sends its artifacts to.
    patches = carried["apply_config_patch"].__self__
    assert patches._client is files._client and patches._threads is built.threads
    assert patches._keep == built.executor._pipeline._orchestrator.artifact
    assert patches._timeout_s == 30
    # What was collected is asked for through the query proxy's socket, as the endpoints
    # name it, by one asker for both tools; their work touches no instance, as the work
    # of the tool that lists the nodes touches none.
    queries = carried["query_logs"].__self__
    assert carried["query_metrics"].__self__ is queries
    assert queries._client is built.telemetry and queries._timeout_s == 30
    assert queries._threads is built.threads
    assert built.telemetry._transport._pool._uds == "/run/pinka/query.sock"
    assert built.telemetry.timeout == httpx.Timeout(30) and built.telemetry.trust_env is False
    assert built.executor._pipeline._apart == {"list_nodes", "query_logs", "query_metrics"}
    # Another start is another boot.
    other = build()
    assert other.executor.boot != built.executor.boot


def test_the_settings_bound_what_they_name(host: Path) -> None:
    settings(
        host,
        command_threads=3,
        max_calls_per_run=7,
        approval_grace_s=11,
        command_grace_s=12,
        orchestrator_timeout_s=13,
        validator_timeout_s=14,
        telemetry_timeout_s=16,
        artifact_cap_bytes=70_000,
        count_limit_bytes=80_000,
    )
    built = build()
    pipeline = built.executor._pipeline
    commands: Any = pipeline._commands
    assert built.threads._max_workers == 3 and commands._threads is built.threads
    assert (commands._cap, commands._count, commands._grace_s) == (70_000, 80_000, 12)
    assert (pipeline._sessions._max_calls, pipeline._grace_s) == (7, 11)
    assert pipeline._sessions is built.executor._sessions
    assert pipeline._orchestrator._timeout_s == 13
    patches: Any = pipeline._handlers["apply_config_patch"]
    assert patches.__self__._timeout_s == 14
    queries: Any = pipeline._handlers["query_logs"]
    assert queries.__self__._timeout_s == 16
    assert built.telemetry.timeout == httpx.Timeout(16)
    assert pipeline._orchestrator._client is built.orchestrator


async def test_the_orchestrator_is_waited_for_as_long_as_the_settings_say(host: Path) -> None:
    settings(host, orchestrator_timeout_s=1)
    built = build()
    async with FakeOrchestrator(host) as fake:
        fake.faults["event"] = "silent"
        began = time.monotonic()
        async with built.life():
            assert not await built.executor.started()
        # Not httpx's own five seconds, nor the settings' thirty by default.
        assert 0.9 < time.monotonic() - began < 3
    for close in built.closing:
        close()


@pytest.mark.parametrize(
    ("spoil", "opened"),
    [
        ("no incus", 0),
        ("no telemetry", 0),
        ("no password", 0),
        ("an empty password", 0),
        ("no certificate", 1),
    ],
)
def test_everything_is_read_before_anything_is_opened_and_what_was_opened_is_closed(
    host: Path, monkeypatch: pytest.MonkeyPatch, spoil: str, opened: int
) -> None:
    made: list[Opa] = []
    closed: list[Opa] = []
    of, close = Opa.of, Opa.close

    def kept(endpoint: Any, bundle_hash: str) -> Opa:
        made.append(of(endpoint, bundle_hash))
        return made[-1]

    def closing(self: Opa) -> None:
        closed.append(self)
        close(self)

    monkeypatch.setattr(Opa, "of", kept)
    monkeypatch.setattr(Opa, "close", closing)
    CASES[spoil][0](host)
    assert main() == 1
    assert len(made) == opened and closed == made


def of_kind(commands: bool) -> Registry:
    """The release's registry with its commands alone, or its handlers' tools alone."""
    tools = tuple(tool for tool in REGISTRY.tools if (tool.command is not None) == commands)
    assert len(tools) > 5
    return Registry.of(REGISTRY.version, tools)


@pytest.mark.parametrize("commands", [True, False])
def test_the_artifact_cap_is_held_against_what_a_command_and_a_handler_s_tool_show(
    host: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, commands: bool
) -> None:
    registry = of_kind(commands)
    monkeypatch.setattr(entry, "load_registry", lambda: registry)
    most = max(
        tool.command.max_output_bytes if tool.command is not None else tool.max_output_bytes or 0
        for tool in registry.tools
    )
    assert most == 65536
    settings(host, artifact_cap_bytes=most)
    assert build().executor.boot
    settings(host, artifact_cap_bytes=most - 1)
    with pytest.raises(ValueError, match=r"^artifact_cap_bytes is below"):
        build()


async def test_a_bundle_that_is_none_to_act_on_does_not_end_the_start(host: Path) -> None:
    (host / "empty").mkdir()
    settings(host, bundle_dir=str(host / "empty"))
    async with FakeOrchestrator(host) as fake:
        built = build()
        async with built.life():
            for _ in range(400):
                if fake.taken:
                    break
                await asyncio.sleep(0.01)
            (event,) = fake.taken
            assert (event.type, dict(event.data)) == (
                "potka.exec.started",
                {"boot": built.executor.boot, "fault": "bundle_unreadable"},
            )
            assert await built.executor.ready() == "bundle_unreadable"
    assert built.orchestrator.is_closed


async def test_the_built_service_asks_what_the_host_s_files_name_and_closes_it_at_its_stop(
    host: Path, caplog: pytest.LogCaptureFixture
) -> None:
    real = build()
    closed: list[int] = []
    closing = tuple(functools.partial(closed.append, number) for number in range(3))
    built = dataclasses.replace(real, closing=closing)
    async with built.life():
        # No orchestrator listens yet where the host's files say it does.
        assert await built.executor.ready() == "start_event_not_taken"
        async with FakeOrchestrator(host) as fake:
            with caplog.at_level(logging.WARNING, logger="potka.exec.app"):
                # The release's bundle is one to act on; nothing listens at the engine's address.
                assert await built.executor.ready() == "policy_unavailable"
            (event,) = fake.taken
            assert dict(event.data) == {"boot": built.executor.boot, "fault": None}
        assert built.orchestrator.is_closed is False and built.telemetry.is_closed is False
        assert closed == []
    assert [r.getMessage() for r in caplog.records] == [
        "not ready: start_event_not_taken",
        "not ready: policy_unavailable (PolicyUnavailable)",
    ]
    assert built.orchestrator.is_closed and built.telemetry.is_closed
    assert built.threads._shutdown and closed == [0, 1, 2]
    for close in real.closing:
        close()


async def test_what_the_service_holds_open_is_closed_each_whatever_became_of_the_other(
    host: Path,
) -> None:
    real = build()
    closed: list[int] = []

    def broken() -> None:
        closed.append(0)
        raise RuntimeError("it cannot be closed")

    built = dataclasses.replace(real, closing=(broken, functools.partial(closed.append, 1)))
    with pytest.raises(RuntimeError, match="it cannot be closed"):
        async with built.life():
            pass
    assert closed == [0, 1] and built.orchestrator.is_closed and built.telemetry.is_closed
    assert built.threads._shutdown
    for close in real.closing:
        close()
