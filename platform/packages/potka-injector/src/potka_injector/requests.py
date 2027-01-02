"""What the orchestrator sends with each of a run's phases: the run's nodes and its steps.

The injector is told what it needs and no more: the instances under their
neutral aliases, the paths that matter to a fault, and the steps with their
parameters filled in. No scenario's name, version or title is in a request,
and a key that says one is a key the model has not.

A step is read as the library's own: a primitive the library has, with
parameters that fit it, on a node of the run. So a request that could not be
carried out is refused before anything is asked of a target. What was read is
restricted: it says what the fault is.
"""

from __future__ import annotations

import hashlib
import posixpath
from typing import Annotated, Any, Literal

from potka_core.bodies import Model
from potka_core.canonical import canonical_json
from potka_incus.client import NAME_RE
from potka_primitives.base import Params, Primitive
from potka_primitives.errors import UnknownName
from potka_primitives.library import primitive
from potka_primitives.values import Alias
from pydantic import AfterValidator, Field, JsonValue, model_validator


def _instance(value: str) -> str:
    if NAME_RE.fullmatch(value) is None:
        raise ValueError("not an instance's name")
    return value


def _path(value: str) -> str:
    usual = value.startswith("/") and value != "/" and posixpath.normpath(value) == value
    if not usual or value.startswith("//") or not value.isprintable():
        raise ValueError("not an absolute path in its normal form")
    return value


Path = Annotated[str, AfterValidator(_path)]
"""An absolute path of printable characters in its normal form; not ``/`` itself."""


class Node(Model):
    """A node of the run: its instance, and the paths that matter to a fault."""

    instance: Annotated[str, AfterValidator(_instance)]
    """The instance behind the alias."""
    kind: Literal["container", "virtual-machine"]
    """What kind of instance it is."""
    readable_paths: tuple[Path, ...]
    """What the agent may read."""
    patchable_paths: tuple[Path, ...]
    """What a tool may patch."""
    fault_write_paths: tuple[Path, ...]
    """What a fault may write."""


class Run(Model):
    """The run's targets."""

    nodes: Annotated[dict[Alias, Node], Field(min_length=1)]
    """Each node under its alias."""


class Step(Model):
    """A fault primitive and its parameters."""

    primitive: Annotated[str, Field(max_length=63)]
    params: dict[str, JsonValue]

    def made(self) -> tuple[Primitive[Any], Params]:
        """The library's primitive and its own model of the parameters.

        Raises:
            ValueError: The library has no such primitive, or the
                parameters do not fit it. Nothing of them is said.
        """
        try:
            found = primitive(self.primitive)
            return found, found.parameters(self.params)
        except (UnknownName, TypeError, ValueError):
            pass
        raise ValueError("not a step of the library")


class Asked(Model):
    """The body of a run's three requests."""

    run: Run
    setup: tuple[Step, ...]
    """The steps that prepare the targets."""
    inject: tuple[Step, ...]
    """The steps that are the fault; none in a control run."""
    otel: dict[Alias, Annotated[str, Field(pattern=r"^[!-~]{1,1024}$")]]
    """For each node, the value of ``OTEL_RESOURCE_ATTRIBUTES`` its instance was given."""
    timeout_s: Annotated[int, Field(ge=1, le=86_400)]
    """The seconds the phase has."""

    @model_validator(mode="after")
    def _fits(self) -> Asked:
        nodes = self.run.nodes
        if len({node.instance for node in nodes.values()}) != len(nodes):
            raise ValueError("an instance given twice")
        if self.otel.keys() != nodes.keys():
            raise ValueError("a value for each node and for no other")
        if any(step.made()[1].node not in nodes for step in (*self.setup, *self.inject)):
            raise ValueError("a step on no node of the run")
        return self

    def digest(self) -> str:
        """The SHA-256 of what a run's three requests have in common: all but the time.

        The parameters are taken as they were sent: one that is null is not
        one left out. What was read has a canonical form: no text of it is none, and the
        library's parameters bound every number.
        """
        same = self.model_dump(mode="json", exclude={"timeout_s"})
        return hashlib.sha256(canonical_json(same)).hexdigest()
