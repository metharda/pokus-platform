"""A run's targets as a tool sees them: nodes, and what a call may name on each.

The context of a run lists its nodes under their neutral aliases, and for
each node its services, the paths a tool may read and patch, and its
endpoints. A patchable path comes with what a patch may write there (its
format: nginx's configuration with the directives a patch may write, or a
plain file of which nothing is run), the command that checks a patch's
result, and the user and the group that command runs as, never root. A
call's arguments are checked against it (`potka_tools.arguments`).

It holds nothing of an instance (no name, no address) and nothing of a
scenario: only what a description of the system says. The service that
registers a run's targets fills it; here its form is checked, in the same
forms a description of the system has, and its content is not doubted,
with two exceptions, refused here too, whoever wrote them: a list of
directives that names one no patch may write (`potka_core.directives`),
and a patchable path that is a unit of systemd's, lies in or holds a place
whose files are run or a directory of systemd's (`potka_core.places`). An
error of its form shows the place and never the input.
"""

from __future__ import annotations

from typing import Annotated, Literal

from potka_core.directives import is_name, never
from potka_core.places import (
    holds_command_place,
    holds_systemd_directory,
    in_command_place,
    in_systemd_directory,
    is_unit_file,
)
from potka_core.shells import is_shell
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from potka_tools.values import is_normal, printable


class Model(BaseModel):
    """The base of the context's models: unknown keys refused, nothing converted, frozen."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        allow_inf_nan=False,
        hide_input_in_errors=True,
    )


def _path(value: str) -> str:
    if not is_normal(value) or not value.isprintable():
        raise ValueError("not an absolute path in its normal form")
    return value


def _word(value: str) -> str:
    if not printable(value):
        raise ValueError("not printable ASCII")
    return value


def _alias(value: str) -> str:
    # A probe is sent to the alias as a host's name: this one is the asking machine itself.
    if value == "localhost":
        raise ValueError("a node's alias is not the asking machine's own name")
    return value


def _command(words: tuple[str, ...] | None) -> tuple[str, ...] | None:
    # A validator runs in a node like a tool's command: a program and its arguments.
    if words is not None and any(is_shell(word) for word in words):
        raise ValueError("a validator is a program and its arguments, never a shell's")
    return words


Alias = Annotated[str, Field(pattern=r"^[a-z][a-z0-9]{0,14}$"), AfterValidator(_alias)]
"""A node's neutral alias, the only name of the node a model sees."""
Unit = Annotated[str, Field(pattern=r"^[a-z0-9@._-]+\.service$", max_length=255)]
"""A systemd service unit."""
AbsolutePath = Annotated[str, AfterValidator(_path)]
"""An absolute path of printable characters in its normal form; not ``/`` itself."""
Name = Annotated[str, Field(pattern=r"^[a-z][a-z0-9]*(-[a-z0-9]+)*$", max_length=63)]
"""An endpoint's name: lowercase words joined by hyphens."""


def _directive(value: str) -> str:
    if not is_name(value):
        raise ValueError("not a directive's name")
    if never(value):
        raise ValueError("a directive that no patch may write")
    return value


def _patchable(value: str) -> str:
    # The catalog's lint holds a description to the same five; a run's context is held anew.
    if (
        is_unit_file(value)
        or in_command_place(value)
        or in_systemd_directory(value)
        or holds_command_place(value)
        or holds_systemd_directory(value)
    ):
        raise ValueError("a place whose files are run, or systemd's")
    return value


Directive = Annotated[str, AfterValidator(_directive)]
"""The name of a directive of nginx's configuration that a patch may write."""
Runner = Annotated[int, Field(ge=1, le=2**31 - 1)]
"""The number of a user or a group that a validator runs as: never 0, which is root."""


def _twice(what: str, values: tuple[str, ...]) -> None:
    if len(set(values)) != len(values):
        raise ValueError(f"{what} given twice")


class Patchable(Model):
    """A path a tool may patch, what a patch may write there, and the command that checks it."""

    path: Annotated[AbsolutePath, AfterValidator(_patchable)]
    """A file, or a directory for every file below it; never where files are run."""
    format: Literal["nginx", "plain"]
    """What the files are: nginx's configuration, or files of which nothing is run."""
    directives: tuple[Directive, ...] | None
    """The directives a patch may write in nginx's configuration; None for a plain path."""
    validator: Annotated[
        Annotated[tuple[Annotated[str, AfterValidator(_word)], ...], Field(min_length=1)] | None,
        AfterValidator(_command),
    ]
    """The command and its arguments, run after a patch; None for no check. No shell."""
    validator_uid: Runner | None
    """The user the validator runs as, never root; None without a validator."""
    validator_gid: Runner | None
    """The group the validator runs as, never root; None without a validator."""

    @model_validator(mode="after")
    def _consistent(self) -> Patchable:
        if (self.directives is None) != (self.format != "nginx"):
            raise ValueError("an nginx path has its directives, and a plain path has none")
        _twice("a directive", self.directives or ())
        runners = (self.validator_uid, self.validator_gid)
        if any((runner is None) != (self.validator is None) for runner in runners):
            raise ValueError(
                "a validator has its user and its group, and a path without one has neither"
            )
        return self


class Endpoint(Model):
    """An endpoint of a node, reached from the run's probe client."""

    name: Name
    """The endpoint's name."""
    scheme: Literal["http", "https", "tcp"]
    """How the endpoint is spoken to."""
    port: Annotated[int, Field(ge=1, le=65535)]
    """Its TCP port."""
    path: Annotated[str, Field(pattern=r"^/[!-~]*$")] | None
    """The path of an http or https endpoint; None for tcp."""

    @model_validator(mode="after")
    def _path_of_http(self) -> Endpoint:
        if (self.path is None) != (self.scheme == "tcp"):
            raise ValueError("an http or https endpoint has a path, and a tcp endpoint has none")
        return self


class NodeContext(Model):
    """One node of a run."""

    alias: Alias
    """The node's alias."""
    services: tuple[Unit, ...]
    """Its services."""
    readable_paths: tuple[AbsolutePath, ...]
    """The files and directories a tool may read."""
    patchable_paths: tuple[Patchable, ...]
    """The files and directories a tool may patch; each can be read too."""
    endpoints: tuple[Endpoint, ...]
    """Its endpoints."""

    @model_validator(mode="after")
    def _distinct(self) -> NodeContext:
        _twice("a service", self.services)
        _twice("a readable path", self.readable_paths)
        _twice("a patchable path", tuple(entry.path for entry in self.patchable_paths))
        # One entry, and so one format, one list and one validator, for every file.
        paths = tuple(entry.path for entry in self.patchable_paths)
        if any(inner.startswith(outer + "/") for outer in paths for inner in paths):
            raise ValueError("patchable paths inside each other")
        _twice("an endpoint", tuple(endpoint.name for endpoint in self.endpoints))
        return self

    @property
    def readable(self) -> tuple[str, ...]:
        """Every path a tool may read: the readable ones and the patchable ones."""
        return (*self.readable_paths, *(entry.path for entry in self.patchable_paths))

    @property
    def patchable(self) -> tuple[str, ...]:
        """Every path a tool may patch."""
        return tuple(entry.path for entry in self.patchable_paths)

    def url(self, name: str) -> str | None:
        """What a probe is given for the http or https endpoint NAME, or None without one.

        The host is the node's alias, never an instance's name or address.
        """
        for endpoint in self.endpoints:
            if endpoint.name == name and endpoint.scheme != "tcp":
                return f"{endpoint.scheme}://{self.alias}:{endpoint.port}{endpoint.path}"
        return None


class Context(Model):
    """The nodes of a run."""

    nodes: tuple[NodeContext, ...]
    """The nodes, no alias twice."""

    @model_validator(mode="after")
    def _distinct(self) -> Context:
        _twice("an alias", tuple(node.alias for node in self.nodes))
        return self

    def node(self, alias: str) -> NodeContext | None:
        """The node of this alias, or None."""
        return next((node for node in self.nodes if node.alias == alias), None)
