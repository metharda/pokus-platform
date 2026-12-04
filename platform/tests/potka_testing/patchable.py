"""A patchable path's entry, as a description of a system and a run's context both write it."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

DIRECTIVES = ("listen", "location", "proxy_pass", "root", "server", "server_name")
"""Directives a patch may write in the tests' nginx files."""
RUNNER = 33
"""The user and the group the tests' validators run as."""


def nginx(
    path: str,
    validator: Sequence[str] | None = ("nginx", "-t"),
    directives: Sequence[str] = DIRECTIVES,
) -> dict[str, Any]:
    """The entry of a path that holds nginx's configuration."""
    return {**plain(path, validator), "format": "nginx", "directives": list(directives)}


def plain(path: str, validator: Sequence[str] | None = None) -> dict[str, Any]:
    """The entry of a path of which nothing is run."""
    runner = None if validator is None else RUNNER
    return {
        "path": path,
        "format": "plain",
        "directives": None,
        "validator": None if validator is None else list(validator),
        "validator_uid": runner,
        "validator_gid": runner,
    }
