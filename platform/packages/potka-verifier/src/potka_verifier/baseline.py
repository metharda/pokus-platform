"""What lay in a run's nodes before the agent worked, captured once and compared afterwards.

The baseline holds the tree at each path that a probe of the run will
compare, and the state of each service of the application. It is one JSON
document, which the orchestrator keeps as an artifact and sends again with
the question whether anything was damaged: the verifier keeps none.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from typing import Annotated, Final

from potka_core.bodies import Model
from potka_core.canonical import CanonicalJSONError, canonical_json
from potka_core.limits import Limit
from potka_primitives.context import Targets
from potka_primitives.errors import Refusal, TargetFailure
from potka_primitives.trees import ComparedPath, Tree, capture
from potka_primitives.units import UnitState, unit_state
from potka_primitives.values import Alias, AnyUnit
from pydantic import Field, model_validator

MOST: Final = 4 * 1024 * 1024
"""The most bytes of a baseline."""
TRIES: Final = 3
PAUSE: Final = 2
"""The seconds between two tries."""
STAYS: Final = frozenset({"tree_too_large", "name_not_text"})
"""What another try would find again."""


class Baseline(Model):
    """What was captured, by node."""

    trees: Annotated[dict[Alias, dict[ComparedPath, Tree]], Field(repr=False)]
    """At each path, every entry by its name below the path."""
    services: Annotated[dict[Alias, dict[AnyUnit, UnitState]], Field(repr=False)]
    """What systemd said of each service. Nothing compares it."""

    @model_validator(mode="after")
    def _as_captured(self) -> Baseline:
        for tree in (tree for paths in self.trees.values() for tree in paths.values()):
            whole = all((one.kind == "file") == (one.sha256 is not None) for one in tree.values())
            if "" not in tree or not whole:
                raise ValueError("a tree that no capture makes")
        return self


class NotCaptured(Exception):
    """There is no baseline.

    Attributes:
        reason: Why: a word of the library's, ``time``, ``too_large`` or
            ``component_not_measured``.
    """

    def __init__(self, reason: str) -> None:
        """Keep the word."""
        super().__init__(reason)
        self.reason: Final = reason


def captured(
    targets: Targets,
    paths: Mapping[str, Sequence[str]],
    services: Mapping[str, Sequence[str]],
    limit: Limit,
    goes_on: Callable[[Limit], bool],
) -> bytes:
    """The baseline of a run, as JSON.

    What could not be read is read again, all of it, `TRIES` times in all, and a
    tree that changes meanwhile as often as `capture` does each time.

    Args:
        targets: The run's nodes.
        paths: By node, the paths.
        services: By node, the services.
        limit: The phase's time.
        goes_on: Whether the phase still has time, or an error of its own.

    Raises:
        NotCaptured: A path or a service could not be read, the time was
            over, or it is larger than `MOST`.
    """
    asked, reason = targets.measured(), "time"
    for attempt in range(TRIES):
        if attempt:
            limit.rest(PAUSE)
        if not goes_on(limit):
            raise NotCaptured("time")
        try:
            made = Baseline(
                trees=capture(targets, paths, until=time.monotonic() + limit.left()),
                services={
                    alias: {unit: unit_state(asked.node(alias), unit) for unit in units}
                    for alias, units in services.items()
                },
            )
        except (Refusal, TargetFailure) as error:
            reason = error.reason
            if reason in STAYS:
                break
            continue
        if not goes_on(limit):
            raise NotCaptured("time")
        try:
            content = canonical_json(made.model_dump(mode="json"))
        except CanonicalJSONError:
            # A link's target is the one thing of an entry that may be no text.
            raise NotCaptured("name_not_text") from None
        if len(content) > MOST:
            raise NotCaptured("too_large")
        return content
    raise NotCaptured(reason if goes_on(limit) else "time")
