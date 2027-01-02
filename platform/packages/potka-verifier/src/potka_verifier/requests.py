"""What the orchestrator sends with each of a run's phases: the run's nodes and its probes.

The verifier is told what its probes need and no more: the instances under
their neutral aliases, what the description of the system says of each, and
the probes with their parameters filled in. No scenario's name, version or
title is in a request, and a key that says one is a key the model has not.

A probe is read as the library's own: one the library has, with parameters
that fit it, on a node of the run. What was read is restricted: it says what
a run is checked for.
"""

from __future__ import annotations

import ipaddress
from typing import Annotated, Any, ClassVar, Literal

from potka_core.bodies import Model
from potka_core.service import Moment
from potka_incus.client import Incus
from potka_primitives import context
from potka_primitives.base import Params, Probe
from potka_primitives.errors import UnknownName
from potka_primitives.library import probe
from potka_primitives.nginx import NginxConfigValid
from potka_primitives.trees import ComparedPath
from potka_primitives.values import Alias, AnyUnit, Instance
from pydantic import AfterValidator, Field, JsonValue, model_validator

from potka_verifier.baseline import Baseline

Name = Annotated[str, Field(pattern=r"^[a-z][a-z0-9]*(-[a-z0-9]+)*$", max_length=63)]
"""The name of an endpoint or of a component, as a description gives one."""
Seconds = Annotated[int, Field(ge=1, le=86_400)]
Runner = Annotated[int, Field(ge=1, le=2**31 - 1)]
"""The number of a user or a group: never 0, which is root."""


def _of_a_target(value: str) -> str:
    # The probe client asks there: an address that leads to itself, or to no one, is no node's.
    found = ipaddress.ip_address(value)
    own = found.is_loopback or found.is_unspecified or found.is_multicast or found.is_reserved
    if own or getattr(found, "ipv4_mapped", None) is not None:
        raise ValueError("no address of a node")
    return value


class Endpoint(Model):
    """An endpoint of a node, as the probe client reaches it."""

    scheme: Literal["http", "https", "tcp"]
    port: Annotated[int, Field(ge=1, le=65_535)]
    path: Annotated[str, Field(pattern=r"^/[!-~]*$")] | None
    """The path of an http or https endpoint; null for tcp."""

    @model_validator(mode="after")
    def _path_of_http(self) -> Endpoint:
        if (self.path is None) != (self.scheme == "tcp"):
            raise ValueError("an http or https endpoint has a path, and a tcp endpoint has none")
        return self


class Validator(Model):
    """The command that checks a node's nginx configuration, and who runs it."""

    argv: tuple[str, ...]
    uid: Runner
    gid: Runner


class Node(Model):
    """A node of the run: its instance, and what the system's description says of it."""

    instance: Instance
    """The instance behind the alias."""
    kind: Literal["container", "virtual-machine"]
    """What kind of instance it is."""
    address: Annotated[str, AfterValidator(_of_a_target)]
    """Its IP address on the run's network."""
    services: tuple[AnyUnit, ...]
    """The services of the application."""
    endpoints: dict[Name, Endpoint]
    components: tuple[Name, ...]
    """The background components that run there."""
    validator: Validator | None
    """The check of its nginx path; null without one."""

    def described(self) -> context.Described:
        """The same in the library's own form.

        Raises:
            ValueError: The address is none, or the check is not nginx's,
                or root's.
        """
        check = self.validator
        return context.Described(
            address=self.address,
            endpoints={
                name: context.Endpoint(one.scheme, one.port, one.path)
                for name, one in self.endpoints.items()
            },
            check=None if check is None else context.Check(check.argv, check.uid, check.gid),
        )

    @model_validator(mode="after")
    def _of_the_library(self) -> Node:
        self.described()
        return self


class Run(Model):
    """The run's targets, and what its probes are asked with."""

    nodes: Annotated[dict[Alias, Node], Field(min_length=1)]
    """Each node under its alias."""
    probe_client: Instance
    """The instance the network's probes ask from; no node of the run."""
    probe_key: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$", repr=False)]
    """32 bytes of the run's own, from which the probes make what they leave."""

    @model_validator(mode="after")
    def _apart(self) -> Run:
        instances = [self.probe_client, *(node.instance for node in self.nodes.values())]
        addresses = [node.address for node in self.nodes.values()]
        if any(len(set(one)) != len(one) for one in (instances, addresses)):
            raise ValueError("an instance or an address given twice")
        return self

    def can_ask(self, probe: Probe[Any], params: Params) -> bool:
        """Whether the run has the node of PARAMS, and that node all that PROBE asks of it."""
        node = self.nodes.get(params.node)
        if node is None or (isinstance(probe, NginxConfigValid) and node.validator is None):
            return False
        asked = ((node.endpoints.get(one.endpoint), one.http) for one in probe.endpoints(params))
        return all(one is not None and (one.path is not None or not http) for one, http in asked)

    def targets(self, client: Incus) -> context.Targets:
        """The library's view of the run, through CLIENT."""
        return context.Targets(
            client,
            {alias: node.instance for alias, node in self.nodes.items()},
            self.probe_client,
            described={alias: node.described() for alias, node in self.nodes.items()},
            probe_key=bytes.fromhex(self.probe_key),
        )


class Step(Model):
    """A probe and its parameters."""

    probe: Annotated[str, Field(max_length=63, repr=False)]
    params: Annotated[dict[str, JsonValue], Field(repr=False)]

    def made(self) -> tuple[Probe[Any], Params]:
        """The library's probe and its own model of the parameters.

        Raises:
            ValueError: The library has no such probe, or the parameters
                do not fit it. Nothing of them is said.
        """
        try:
            found = probe(self.probe)
            return found, found.parameters(self.params)
        except (UnknownName, TypeError, ValueError):
            pass
        raise ValueError("not a probe of the library")


Steps = Annotated[tuple[Step, ...], Field(min_length=1)]


class Asked(Model):
    """What every request with work has."""

    run: Run
    timeout_s: Seconds
    """The seconds the phase has."""
    compares: ClassVar[bool] = False
    """Whether what was captured before the agent worked comes with the request."""

    def steps(self) -> tuple[Step, ...]:
        """Every probe of the request."""
        return ()

    def longest(self) -> int:
        """The seconds its probes take in all when each takes as long as it may."""
        return sum(probe.longest(params) for probe, params in map(Step.made, self.steps()))

    def until_lost(self) -> int:
        """The seconds they take beside that where their nodes run no command any more."""
        return sum(probe.until_lost() for probe, _ in map(Step.made, self.steps()))

    @model_validator(mode="after")
    def _on_its_nodes(self) -> Asked:
        for found, params in (step.made() for step in self.steps()):
            if not self.run.can_ask(found, params):
                raise ValueError("a probe that the run's description does not fit")
            if found.compared(params) and not self.compares:
                raise ValueError("a probe that compares, and nothing to compare with")
        return self


class Probed(Asked):
    """A request with the probes that decide."""

    probes: Steps

    def steps(self) -> tuple[Step, ...]:
        """These."""
        return self.probes


class Prepared(Asked):
    """What must be so before the fault: all of it decides.

    What the system's probes and the scenario's both ask is asked once, so they must expect
    the same of it.
    """

    probes: tuple[Step, ...]
    """The scenario's own; it may have none."""
    health: Steps
    """The system's."""

    def steps(self) -> tuple[Step, ...]:
        """Both."""
        return (*self.probes, *self.health)

    @model_validator(mode="after")
    def _of_one_mind(self) -> Prepared:
        ours = [(found.asks(params), params) for found, params in map(Step.made, self.probes)]
        asked = {asks for asks, _ in ours} - {None}
        for found, params in map(Step.made, self.health):
            asks = found.asks(params)
            if asks in asked and (asks, params) not in ours:
                raise ValueError("a health probe that expects what the scenario does not")
        return self


class Confirmed(Probed):
    """The same, with the health probes that are asked beside them and decide nothing."""

    health: tuple[Step, ...]

    def steps(self) -> tuple[Step, ...]:
        """Both."""
        return (*self.probes, *self.health)


class Captures(Asked):
    """What is captured before the agent works."""

    paths: Annotated[dict[Alias, tuple[ComparedPath, ...]], Field(repr=False)]
    """By node, every path whose tree the run's probes compare afterwards."""

    @model_validator(mode="after")
    def _of_its_nodes(self) -> Captures:
        if not self.paths.keys() <= self.run.nodes.keys():
            raise ValueError("paths of no node of the run")
        if any(len(set(paths)) != len(paths) for paths in self.paths.values()):
            raise ValueError("a path given twice")
        return self


class Compares(Probed):
    """What may have been damaged, and what lay there before the agent worked."""

    baseline: Baseline
    compares: ClassVar[bool] = True

    @model_validator(mode="after")
    def _has_its_paths(self) -> Compares:
        trees = self.baseline.trees
        if not trees.keys() <= self.run.nodes.keys():
            raise ValueError("trees of no node of the run")
        for found, params in (step.made() for step in self.steps()):
            if not set(found.compared(params)) <= trees.get(params.node, {}).keys():
                raise ValueError("a path that was not captured")
        return self


class Polls(Confirmed):
    """What is asked again and again while the agent works."""

    interval_s: Seconds
    """The seconds from one round's start to the next one's."""
    first_round: Annotated[int, Field(ge=1, le=2**31 - 1)]
    """The number of this poll's first round; above 1 when it goes on with an earlier one."""
    state: Literal["never", "resolved", "relapsed"]
    """What the earlier one's rounds came to."""
    held: Moment | None
    """The end of a round of the earlier one that passed and waits for its round trip."""

    @model_validator(mode="after")
    def _goes_on(self) -> Polls:
        if self.first_round == 1 and (self.state != "never" or self.held is not None):
            raise ValueError("a first round comes after none")
        if self.state == "resolved" and self.held is not None:
            raise ValueError("no round waits after one that counted")
        return self


class Settled(Probed):
    """What decides the run, once it has settled."""

    settle_s: Annotated[int, Field(ge=0, le=3_600)]
    """The seconds to wait before the first probe."""


class Nothing(Model):
    """The body of a request that says all by its path."""
