"""A run's registration with the executor, for the tests."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from potka_executor.sessions import Registration
from potka_tools.registry import Registry, load_registry

from potka_testing.tool_context import context

PLATFORM = Path(__file__).resolve().parents[2]
REGISTRY = load_registry(PLATFORM / "tools" / "registry")
"""The release's registry."""
RUN = "01JE4Z7Q8M5T2V9X3B6C1D0F4G"
OTHER_RUN = "01JE4Z7Q8M5T2V9X3B6C1D0F4H"
TOKEN = "s3ss10n-T0ken_" + "a" * 30
OTHER_TOKEN = "0ther-T0ken_" + "b" * 30
INSTANCES = {"web": "t-4f9a1c", "db": "t-77b2e0"}
PROBE_CLIENT = "p-0c3d5e"
TOOLS = ("get_service_status", "tail_journal", "restart_service", "apply_config_patch")
EVIDENCE_TOOLS = ("get_service_status", "tail_journal")


def registration(registry: Registry = REGISTRY, **changes: Any) -> dict[str, Any]:
    """A registration of the run `RUN` as JSON data, with CHANGES to its keys.

    Two nodes, ``web`` and ``db``, with what the tests' context holds of
    each (`potka_testing.tool_context`).
    """
    nodes = [
        {**node, "instance": INSTANCES[node["alias"]], "kind": "container"}
        for node in json.loads(context().model_dump_json())["nodes"]
    ]
    said: dict[str, Any] = {
        "run_id": RUN,
        "session_token": TOKEN,
        "nodes": nodes,
        "probe_client": PROBE_CLIENT,
        "registry_hash": registry.hash,
        "tools": list(TOOLS),
        "evidence_tools": list(EVIDENCE_TOOLS),
        "mode": "autonomous_low_risk",
        "budgets": {"max_mutating_calls": 3, "max_same_action_repeats": 1},
        "thresholds": {
            "min_action_confidence": 0.5555555555555556,
            "min_diagnosis_confidence": 0.4444444444444444,
        },
        "approval_timeout_s": 300,
    }
    return {**said, **changes}


def registered(registry: Registry = REGISTRY, **changes: Any) -> Registration:
    """`registration` as the executor reads a request's body."""
    return Registration.model_validate_json(json.dumps(registration(registry, **changes)))
