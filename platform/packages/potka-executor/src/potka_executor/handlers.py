"""The executor's own work for the tools that have no command.

A handler is started like a command: by the pipeline, under the call's
permit, which it is given with the call its work is done on. What it
answers is an output like a command's.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any, Final

from potka_tools.arguments import Call
from potka_tools.context import Context, NodeContext

from potka_executor.files import READS, Files
from potka_executor.outputs import Stream
from potka_executor.patch import PATCHES, Patches
from potka_executor.pipeline import Ask, Done, Handler, Permit
from potka_executor.queries import LOGS, METRICS, Queries

APART: Final = frozenset({"list_nodes", LOGS, METRICS})
"""The handlers whose work touches no instance: they answer from the run's
registration, or from what was collected of the run."""


def _node(node: NodeContext) -> dict[str, Any]:
    """What a model is told of a node: what a tool may name on it, and nothing of its instance."""
    return {
        "alias": node.alias,
        "services": list(node.services),
        "readable_paths": list(node.readable),
        "patchable_paths": list(node.patchable),
        "endpoints": [
            {
                "name": endpoint.name,
                "scheme": endpoint.scheme,
                "port": endpoint.port,
                "path": endpoint.path,
            }
            for endpoint in node.endpoints
        ],
    }


def nodes_text(context: Context) -> bytes:
    """What `list_nodes` answers for a run whose nodes are CONTEXT's."""
    nodes = [_node(node) for node in context.nodes]
    text = json.dumps({"nodes": nodes}, indent=1, ensure_ascii=True) + "\n"
    return text.encode("ascii")


async def list_nodes(permit: Permit, call: Call, ask: Ask) -> Done:
    """The run's nodes as its registration names them: aliases, services, paths, endpoints.

    The answer is made from what the tools' checks hold of the run, which
    has no instance's name in it.
    """
    return Done(status="ok", stdout=Stream.whole(nodes_text(permit.admitted.run.context)))


HANDLERS: Final[Mapping[str, Handler]] = MappingProxyType({"list_nodes": list_nodes})
"""The handlers that need nothing of a target, by the name a tool gives."""


def handlers(files: Files, patches: Patches, queries: Queries) -> Mapping[str, Handler]:
    """An executor's handlers: FILES reads, PATCHES patches, QUERIES asks what was collected."""
    own = {READS: files.read, PATCHES: patches.patch, LOGS: queries.logs, METRICS: queries.metrics}
    return MappingProxyType({**HANDLERS, **own})
