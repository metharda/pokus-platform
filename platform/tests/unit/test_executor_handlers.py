"""The executor's own work for the tools that have no command."""

from __future__ import annotations

import json
from collections.abc import Iterator

import pytest
from potka_executor.bundle import bundle_hash
from potka_executor.handlers import HANDLERS, list_nodes, nodes_text
from potka_executor.pipeline import Permit, Recorded
from potka_executor.policy import Decision
from potka_executor.sessions import Sessions
from potka_testing.opa import BUNDLE
from potka_testing.pipelines import unasked
from potka_testing.registrations import (
    INSTANCES,
    PROBE_CLIENT,
    REGISTRY,
    TOKEN,
    registered,
    registration,
)
from potka_tools.arguments import check

pytestmark = pytest.mark.anyio
RELEASE = bundle_hash(BUNDLE)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def permit() -> Iterator[Permit]:
    """A permit for a call of ``list_nodes`` in the tests' run."""
    sessions = Sessions(REGISTRY, max_calls=4)
    sessions.register(registered(tools=["list_nodes"]))
    tool = REGISTRY.tool("list_nodes")
    assert tool is not None
    allowed = Decision(effect="allow", rule_id="read_only", reason="read_only", bundle_hash=RELEASE)
    with sessions.call("agent", TOKEN, "call-1") as admitted:
        call = check(tool, {}, admitted.run.context)
        yield Permit(admitted, Recorded(1, allowed, call), None, RELEASE)


async def test_the_nodes_are_listed_as_the_run_s_registration_names_them(permit: Permit) -> None:
    done = await list_nodes(permit, permit.call, unasked)
    assert (done.status, done.exit_code, done.error, done.post_check) == ("ok", None, None, None)
    assert (done.stderr.kept, done.stdout.cut) == (b"", False)
    # The same text as is measured when the run is registered.
    assert done.stdout.kept == nodes_text(permit.admitted.run.context)
    said = registration()["nodes"]
    assert json.loads(done.stdout.kept) == {
        "nodes": [
            {
                "alias": node["alias"],
                "services": node["services"],
                # Every path a tool may read: what may be patched may be read.
                "readable_paths": [
                    *node["readable_paths"],
                    *(one["path"] for one in node["patchable_paths"]),
                ],
                "patchable_paths": [one["path"] for one in node["patchable_paths"]],
                "endpoints": node["endpoints"],
            }
            for node in said
        ]
    }
    assert [node["alias"] for node in said] == ["web", "db"]


async def test_the_listing_names_no_instance_and_is_plain_text_within_the_tool_s_limit(
    permit: Permit,
) -> None:
    text = (await list_nodes(permit, permit.call, unasked)).stdout.kept
    assert text.isascii() and text.endswith(b"}\n")
    for name in (*INSTANCES.values(), PROBE_CLIENT, TOKEN, "instance", "validator", "nginx -t"):
        assert name.encode() not in text
    tool = REGISTRY.tool("list_nodes")
    assert tool is not None and tool.max_output_bytes is not None
    assert len(text) <= tool.max_output_bytes


def test_the_handlers_are_tools_of_the_registry_that_have_no_command() -> None:
    assert set(HANDLERS) == {"list_nodes"}
    for name in HANDLERS:
        tool = REGISTRY.tool(name)
        assert tool is not None and tool.command is None and tool.handler is not None
    with pytest.raises(TypeError):
        HANDLERS["read_file"] = list_nodes  # type: ignore[index]
