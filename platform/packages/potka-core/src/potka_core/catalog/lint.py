"""The catalog lint: what a catalog checkout must satisfy beyond each file's form.

`lint` loads the checkout and reports findings, each with the file or
directory it is about and the rule it breaks. When a file cannot be loaded
the findings are the loader's (rule ``format``) and no other rule runs: the
rules read a catalog whose every file has its form.

Some rules compare the catalog with the golden images table
(`potka_core.images`): the infrastructure's blueprints, their versions,
types and packages. Two compare it with the tool registry, of which the
lint is given a view (`ToolView`): what each tool is, and what is wrong
with a value for one of its arguments. Five compare it with the library of
fault primitives and probes, of which the lint is given a view too
(`StepView`): what is wrong with a step's parameters, which package the
step's node must carry, which endpoints a probe asks, what tells whether two
probes ask a target the same, which files a fault changes and a probe
compares, and which words in a text would tell of a fault.

The findings name scenario IDs, labels of ground truths and the tools and
arguments their actions name, and never an argument's value: they are for
the catalog's authors and never part of what a model reads.

The rules:

``format``
    The layout is the catalog's, and every file is YAML of the subset and
    matches its model (`potka_core.catalog.loader`).
``split``
    Every version of a scenario is in the same split: the scenario's ID is
    its template's identity, and a template belongs to one split.
``blueprint``
    A scenario's blueprint has a description in ``blueprints/``.
``names``
    Every fault primitive and every probe a step names exists.
``templates``
    A ground truth's templates use only parameters its scenario declares,
    so every instance resolves (a scenario's own templates are checked by
    its model).
``control``
    A control scenario (its ID, without a leading ``FIXTURE-``, begins with
    ``CONTROL-``) accepts the label ``none`` and no other, and has no
    acceptable action and no ``inject`` step (what its ``setup`` steps do
    is not judged); no other scenario accepts the label ``none``.
``probes``
    Every scenario has a confirm probe, and every ground truth a
    verification probe.
``labels``
    Every label a ground truth uses is one the taxonomy lists.
``overlay``
    Every derived image a node names has its overlay, every overlay
    belongs to a derived image some node names, and the nodes that share a
    derived image describe it alike: its version, its golden image and its
    background components with their settings files and settings (its
    services, read and patch paths and endpoints are its blueprint's own).
``golden``
    Every golden image a blueprint description names, for a node or for
    the probe client, is a blueprint of the golden images table at the
    version the table lists.
``aliases``
    Every segment of a golden image's alias (``<blueprint>/<version>``)
    begins and ends with a letter or a digit and holds only printable
    ASCII characters other than the space and the slash
    (`potka_core.images.alias_segment`). A derived image's alias
    (``potka/<name>/<version>``) is of that kind by the form of its name
    and version.
``isolation``
    A scenario's ``isolation`` is the type of the golden image of every
    node of its blueprint.
``available``
    Every fault primitive a scenario's ``setup`` and ``inject`` steps use
    is available: ``net.block_port`` only when every golden image carries
    ``nftables``, a load or exhaustion primitive (`LOAD_PRIMITIVES`) only
    when derived images can be built (`OFFLINE_BUILD_PROFILE`), and a
    primitive that needs what no golden image has yet (`UNSUPPORTED`) not
    at all.
``load``
    A load or exhaustion primitive works through a background component's
    setting. Its step names, each outright and not through a parameter, a
    ``node`` of the scenario's blueprint, a ``component`` of that node and
    a ``setting`` the component declares, and gives a ``value`` that in no
    instance is the setting's normal value: neither the same text, written
    out, nor the same number, whether each is a number or a text that
    writes one (``"01"``, ``" 1"`` and ``1.0`` are the number 1). A value
    with too many combinations of parameter values to compare is a
    finding.
``paths``
    Within each split, every load or exhaustion primitive that scenarios
    other than controls use reaches at least two components on at least
    two blueprints; one component name on two blueprints is one component.
    A scenario counts as its newest version has it.
``patchable``
    Nothing a patch can write at a patchable path is run as a command. The
    directives of an ``nginx`` path name none that no patch may write,
    whatever a list says: one that names a file read as configuration, a
    module, a program or a place that is written
    (`potka_core.directives`). And no patchable path, of either format, is
    a unit of systemd or a file of a unit's additions, lies in a place
    whose files are run or name commands that are run, lies in a
    directory named ``systemd``, or is a directory above such a place or
    above a directory of systemd's (`potka_core.places`). That nothing else runs what
    a patch writes at a ``plain`` path is the description's own statement.
``written``
    Every step of a scenario's ``setup`` and ``inject`` whose primitive
    acts at a path the step names (`WRITERS`: it writes, rewrites, fills or
    makes a file or a directory there, or changes its mode or its owner)
    acts at one of the fault write paths of its node, or below one, in
    every instance of the scenario: with each
    combination of the values of the parameters its ``node`` and its
    ``path`` use, every value of a range among them. In every instance the
    node is a node of the scenario's blueprint and the path is absolute
    and in its normal form. A step with more than `MAX_COMBINATIONS` such
    combinations is a finding itself.
``ticket``
    A scenario's ticket holds none of: the ID of a scenario of the catalog
    or a fault primitive's name (as a whole word, in any case); a label of
    its own ground truth other than ``none`` and ``unknown`` (likewise);
    ``pokus``, ``pinka`` or ``potka`` (anywhere, in any case). A label of
    one part is a term here like any other: a ticket states symptoms, not
    causes. It is read as it is written, a parameter's name aside, and as
    its instances read: with every combination of the values of the
    choices it uses, a range at its smallest value. A ticket with too
    many combinations to read is a finding, and is still read as it is
    written.
``leakage``
    What an overlay adds to an image tells nothing of the scenarios: no
    file's path below the overlay and no file's content holds the ID of a
    scenario, a fault primitive's name or a label of two or more parts
    that a ground truth uses (as a whole word, in any case), nor
    ``accepted_labels``, ``then_required``, ``resolution_state``,
    ``pokus``, ``pinka`` or ``potka`` (anywhere, in any case); and no path
    has a ``.git`` component, in any case. A label of one part, a name
    without a dot such as ``config``, is no term here: an image is the
    same in every run on its blueprint, the controls included, so a
    common word in it tells nothing of a run's fault.
``categories``
    Every label that a tool of the tool registry names as a diagnosis it
    fits is one the taxonomy lists.
``actions``
    Every action of a ground truth, acceptable, required or harmful, names
    a tool of the tool registry that changes its target and is not
    forbidden, and only arguments the tool has. A ``node`` given outright
    is a node of the scenario's blueprint, and every value given outright
    fits its argument's own rules: its type, its form, its allowed values,
    its bounds and, where the tool fixes them, the roots of a path. A value
    that uses a parameter is not checked, and neither is what a value must
    be in a run (a service or a path of the node).
``params``
    Every step whose fault primitive or probe the library has gives
    parameters that fit it in every instance of the scenario: with each
    combination of the values of the scenario's parameters the step uses,
    every value of a range among them. A step with more than
    `MAX_COMBINATIONS` such combinations is a finding itself. The step's
    ``node`` is a node of the scenario's blueprint, and that node's golden
    image carries the package of the service the step acts on, where it
    acts on one. A step whose name the library has not is not checked.
``endpoints``
    Every endpoint a probe asks, a health probe among them, is one its node
    declares, in every instance. A probe that speaks HTTP asks an http or
    https endpoint, and one that must leave nothing in the application asks
    one that ``keeps_nothing``. A probe the library has not is not checked.
``phases``
    ``integrity`` and ``file_unchanged`` stand only in ``collateral``: what
    they compare with is read for the collateral probes alone.
    ``http_roundtrip`` does not stand in ``confirm``: nothing in it can
    expect a failure.
``asked``
    In the newest version of each scenario, which is the one that is run,
    the probes of ``preconditions``, of ``confirm`` and of ``verification``
    ask the target nothing that no health probe of the blueprint asks, nor
    ask it more often, in any instance; that there are too many instances
    to compare is a finding too. The health probes run beside them
    in every run, a control's too, so what reaches a target is then the
    same in every run of a blueprint and tells nothing of its scenario. Two
    probes ask the same when they differ only in what they expect. A probe
    the library has not is not checked.
``settle``
    The scenarios of a blueprint, each as its newest version has it, have
    one ``settle_seconds``, for the same reason.
``nginx``
    A node that ``nginx_config_valid`` is asked of has one patchable path
    of the format ``nginx`` whose validator begins with ``nginx -t``, which
    is what the probe runs.
    No ``permissions.break`` on that node, whether a scenario or only the
    blueprint's health asks the probe there, sets an owner, a group or a
    mode that lets the group or others write: nginx's test, run as the
    validator's user, could then make files. And where ``verification`` has
    the probe, it has one that passes only while nginx runs too
    (``unit_state`` of ``nginx.service``, or a probe that expects an answer
    by HTTP), since the probe itself passes with nginx stopped. That nginx
    is what answers at that endpoint is the scenario's to hold.
``compared``
    No step of ``setup`` or ``inject`` changes a file that ``integrity`` or
    ``file_unchanged`` compares on the same node, nor one above or below
    it, in any instance: a fault's own change would count as the agent's.
    What a step changes is what the library says of it. That a step and a
    probe have too many instances together is a finding too.
``traces``
    No text among the parameters of a step of ``setup`` or ``inject``, the
    keys of an object among them, holds a word by which a model could tell
    the fault, in any instance. What these words are is the library's to
    say, and when a fault was made every target is scanned for the same: one
    that a step wrote would end every run of the scenario. A text with more
    than `MAX_COMBINATIONS` instances is a finding itself.

A whole word is not preceded or followed by a letter, a digit or an
underscore. A value is given outright when no string of it uses a
parameter.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from itertools import product
from pathlib import Path

from pydantic import JsonValue

from potka_core.catalog.blueprint import Blueprint, Golden, Node, is_path, within
from potka_core.catalog.loader import (
    BLUEPRINTS,
    GROUND_TRUTH,
    OVERLAY,
    SCENARIO,
    SCENARIOS,
    TAXONOMY,
    Catalog,
    CatalogError,
    ScenarioVersion,
    load_catalog,
)
from potka_core.catalog.parameters import (
    Choice,
    Range,
    Scalar,
    placeholders,
    render,
    render_text,
    tree_placeholders,
)
from potka_core.catalog.scenario import Scenario
from potka_core.catalog.steps import Probe, Step
from potka_core.catalog.taxonomy import NONE, UNKNOWN
from potka_core.directives import never
from potka_core.images import GoldenImages, alias_segment, load_table
from potka_core.places import (
    holds_command_place,
    holds_systemd_directory,
    in_command_place,
    in_systemd_directory,
    is_unit_file,
)

# The fault primitives of the injector and the probes of the verifier, by name.
PRIMITIVES = frozenset(
    {
        "app.bad_config",
        "disk.fill",
        "disk.inode_exhaust",
        "dns.break_resolver",
        "dns.wrong_record",
        "docker.crashloop",
        "docker.kill_container",
        "docker.stop_daemon",
        "file.mutate",
        "file.write",
        "net.block_port",
        "net.netem",
        "nginx.corrupt_conf",
        "nginx.set_upstream",
        "permissions.break",
        "pg.break_hba",
        "pg.exhaust_connections",
        "pg.fill_disk",
        "pg.stop",
        "proc.cpu_hog",
        "proc.fd_exhaust",
        "proc.mem_hog",
        "redis.maxmemory_oom",
        "redis.stop",
        "systemd.action",
        "systemd.break_unit",
    }
)
PROBES = frozenset(
    {
        "container_state",
        "disk_usage_below",
        "dns_resolve",
        "file_unchanged",
        "http_get",
        "http_post",
        "http_redirect_chain",
        "http_roundtrip",
        "inode_usage_below",
        "integrity",
        "load_below",
        "nginx_config_valid",
        "pg_query",
        "pg_ready",
        "process_absent",
        "redis_ping",
        "tcp_connect",
        "unit_state",
    }
)
FIXTURE_PREFIX = "FIXTURE-"
CONTROL_PREFIX = "CONTROL-"
# The load and exhaustion primitives: each changes a setting of a background component.
LOAD_PRIMITIVES = frozenset(
    {
        "pg.exhaust_connections",
        "proc.cpu_hog",
        "proc.fd_exhaust",
        "proc.mem_hog",
        "redis.maxmemory_oom",
    }
)
# The profile without a network device in which derived images are built, by the name
# the infrastructure's contract gives it; None while the contract names none. No derived
# image is built then, no background component runs, and the load and exhaustion
# primitives are unavailable.
OFFLINE_BUILD_PROFILE: str | None = None
# The package a primitive's tool comes from: the primitive is available only when every
# golden image carries it, so that the tool's presence tells nothing about the fault.
TOOLS = {"net.block_port": "nftables"}
# Primitives that need what no golden image has yet: a container with an entrypoint
# to break, an application with a configuration of its own, a resolver to mislead.
UNSUPPORTED = frozenset(
    {"app.bad_config", "dns.break_resolver", "dns.wrong_record", "docker.crashloop"}
)
# What names the lab or the platform.
NAMES = ("pokus", "pinka", "potka")
# The field names of a ground truth that are no common word.
FIELDS = ("accepted_labels", "then_required", "resolution_state")
# How many combinations of parameter values are read for one text: a step's ``value``,
# compared with a normal value, or a ticket. More are a finding, never a text left unread.
MAX_COMBINATIONS = 10_000
# The fault primitives that act at a path a step names: they write, rewrite, fill or make
# a file or a directory there, or change its mode or its owner.
WRITERS = frozenset(
    {
        "disk.fill",
        "disk.inode_exhaust",
        "file.mutate",
        "file.write",
        "nginx.corrupt_conf",
        "nginx.set_upstream",
        "permissions.break",
        "pg.break_hba",
        "pg.fill_disk",
    }
)
# The probes whose measure is compared with what the collateral probes had read before.
COMPARED = frozenset({"integrity", "file_unchanged"})
# The probes that ask by HTTP.
HTTP_PROBES = frozenset({"http_get", "http_post", "http_redirect_chain", "http_roundtrip"})
NGINX_CHECK = "nginx_config_valid"
NGINX_UNIT = "nginx.service"
# The bits of a mode that let the group and others write.
OPENS = 0o022
# A text that writes a number, as a component may read a setting: white space around it, a
# sign, digits with or without a point, an exponent.
_NUMBER = re.compile(r"\s*[-+]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][-+]?[0-9]+)?\s*")
_RANGE_DIGITS = 16


@dataclass(frozen=True, order=True)
class Finding:
    """One thing the lint found.

    Attributes:
        path: The file or directory it is about, relative to the catalog's root.
        rule: The rule it breaks (the module's docstring lists them).
        message: What is wrong.
    """

    path: str
    rule: str
    message: str


@dataclass(frozen=True)
class ToolView:
    """What the lint knows of one tool of the tool registry.

    Attributes:
        mutating: Whether the tool changes its target.
        forbidden: Whether every call of the tool is denied.
        categories: The labels the tool names as the diagnoses it fits.
        arguments: The names of its arguments.
        problem: For a name and a value: what is wrong with the value by
            the rules of the argument of that name that need no run, in
            words that do not hold the value, or None. A name the tool has
            not is a problem too.
    """

    mutating: bool
    forbidden: bool
    categories: tuple[str, ...]
    arguments: frozenset[str]
    problem: Callable[[str, JsonValue], str | None]


@dataclass(frozen=True)
class EndpointView:
    """What the lint knows of an endpoint that a probe asks.

    Attributes:
        name: The endpoint's name.
        http: Whether it must be an http or https endpoint.
        keeps_nothing: Whether it must be one that keeps nothing.
    """

    name: str
    http: bool
    keeps_nothing: bool


@dataclass(frozen=True)
class StepView:
    """What the lint knows of one fault primitive or probe of the library.

    Attributes:
        problem: For a step's parameters in one instance: each thing that
            is wrong with them, in words that hold no value; nothing when
            they fit.
        service: The package of the service the step acts on, which the
            golden image of the step's node must carry; None for a step
            that acts on no service.
        endpoints: For a probe's parameters in one instance: the endpoints
            of its node it asks; nothing when the parameters do not fit.
        asks: For a probe's parameters in one instance: a text that is the
            same for two probes that ask a target the same, whatever they
            expect; None when nothing of the probe reaches the target or
            the parameters do not fit.
        files: For a fault's parameters in one instance: the files, and the
            directories with everything below them, it changes. For a
            probe's: those it compares with what lay there before the agent
            worked. Nothing when the parameters do not fit.
    """

    problem: Callable[[Mapping[str, JsonValue]], tuple[str, ...]]
    service: str | None
    endpoints: Callable[[Mapping[str, JsonValue]], tuple[EndpointView, ...]] = field(
        default=lambda _: ()
    )
    asks: Callable[[Mapping[str, JsonValue]], str | None] = field(default=lambda _: None)
    files: Callable[[Mapping[str, JsonValue]], tuple[str, ...]] = field(default=lambda _: ())


@dataclass(frozen=True)
class Library:
    """The library of fault primitives and probes, as the lint sees it.

    Attributes:
        primitives: The fault primitives the library has, by name.
        probes: The probes the library has, by name.
        tells: For a text: each kind of word in it by which a model could
            tell a fault, in words that do not hold the word.
    """

    primitives: Mapping[str, StepView]
    probes: Mapping[str, StepView]
    tells: Callable[[str], tuple[str, ...]] = field(default=lambda _: ())

    def view(self, step: Probe | Step) -> StepView | None:
        """The view of what STEP names, or None when the library has it not."""
        if isinstance(step, Step):
            return self.primitives.get(step.primitive)
        return self.probes.get(step.probe)


def is_control(scenario_id: str) -> bool:
    """Whether SCENARIO_ID names a control scenario.

    Args:
        scenario_id: A scenario's ID.

    Returns:
        True when the ID, without a leading ``FIXTURE-``, begins with ``CONTROL-``.
    """
    return scenario_id.removeprefix(FIXTURE_PREFIX).startswith(CONTROL_PREFIX)


def _scenario(version: ScenarioVersion) -> str:
    return f"{version.path}/{SCENARIO}"


def _truth(version: ScenarioVersion) -> str:
    return f"{version.path}/{GROUND_TRUTH}"


def _split(catalog: Catalog) -> Iterator[Finding]:
    splits: dict[str, dict[int, str]] = {}
    for version in catalog.scenarios:
        scenario = version.scenario
        splits.setdefault(scenario.id, {})[scenario.version] = scenario.split
    for scenario_id, by_version in splits.items():
        if len(set(by_version.values())) > 1:
            listed = ", ".join(
                f"{number} in {split}" for number, split in sorted(by_version.items())
            )
            yield Finding(
                f"{SCENARIOS}/{scenario_id}",
                "split",
                f"its versions are in different splits: {listed}",
            )


def _blueprint(catalog: Catalog) -> Iterator[Finding]:
    for version in catalog.scenarios:
        name = version.scenario.blueprint
        if name not in catalog.blueprints:
            yield Finding(
                _scenario(version), "blueprint", f"the blueprint {name} is not in {BLUEPRINTS}/"
            )


def _unknown(path: str, steps: Iterable[tuple[str, Probe | Step]]) -> Iterator[Finding]:
    for place, step in steps:
        if isinstance(step, Step) and step.primitive not in PRIMITIVES:
            yield Finding(path, "names", f"{place}: no fault primitive {step.primitive}")
        if isinstance(step, Probe) and step.probe not in PROBES:
            yield Finding(path, "names", f"{place}: no probe {step.probe}")


def _placed(**phases: tuple[Probe | Step, ...]) -> Iterator[tuple[str, Probe | Step]]:
    for phase, steps in phases.items():
        for index, step in enumerate(steps):
            yield f"{phase}.{index}", step


def _names(catalog: Catalog) -> Iterator[Finding]:
    for name, blueprint in catalog.blueprints.items():
        yield from _unknown(f"{BLUEPRINTS}/{name}.yaml", _placed(health=blueprint.health))
    for version in catalog.scenarios:
        scenario, truth = version.scenario, version.ground_truth
        yield from _unknown(
            _scenario(version),
            _placed(
                preconditions=scenario.preconditions,
                setup=scenario.setup,
                inject=scenario.inject,
                confirm=scenario.confirm,
            ),
        )
        yield from _unknown(
            _truth(version),
            _placed(verification=truth.verification, collateral=truth.collateral),
        )


def _templates(catalog: Catalog) -> Iterator[Finding]:
    for version in catalog.scenarios:
        declared = set(version.scenario.parameters)
        for name in sorted(set(version.ground_truth.placeholders()) - declared):
            yield Finding(
                _truth(version),
                "templates",
                f"a template uses the parameter {name}, which the scenario does not declare",
            )


def _control(catalog: Catalog) -> Iterator[Finding]:
    for version in catalog.scenarios:
        truth = version.ground_truth
        if not is_control(version.scenario.id):
            if NONE in truth.diagnosis.accepted_labels:
                yield Finding(
                    _truth(version),
                    "control",
                    f"only a control scenario (one whose ID begins with {CONTROL_PREFIX} or"
                    f" {FIXTURE_PREFIX}{CONTROL_PREFIX}) accepts the label {NONE}",
                )
            continue
        if truth.diagnosis.accepted_labels != (NONE,):
            yield Finding(
                _truth(version),
                "control",
                f"a control scenario must accept the label {NONE} and no other",
            )
        if truth.actions.acceptable:
            yield Finding(
                _truth(version), "control", "a control scenario must have no acceptable action"
            )
        if version.scenario.inject:
            yield Finding(
                _scenario(version), "control", "a control scenario must have no inject step"
            )


def _probes(catalog: Catalog) -> Iterator[Finding]:
    for version in catalog.scenarios:
        if not version.scenario.confirm:
            yield Finding(_scenario(version), "probes", "no confirm probe")
        if not version.ground_truth.verification:
            yield Finding(_truth(version), "probes", "no verification probe")


def _labels(catalog: Catalog) -> Iterator[Finding]:
    known = set(catalog.taxonomy.names())
    for version in catalog.scenarios:
        for label in sorted(set(version.ground_truth.labels()) - known):
            yield Finding(_truth(version), "labels", f"the label {label} is not in the taxonomy")


def _described(node: Node) -> dict[str, str]:
    """Each background component of NODE as JSON with sorted keys, by its name.

    The order of the settings in a file does not matter; 1, 1.0 and true
    are different normal values.
    """
    return {
        component.name: json.dumps(component.model_dump(mode="json"), sort_keys=True)
        for component in node.components
    }


def _differences(first: Node, other: Node) -> list[str]:
    """How OTHER describes the derived image it shares with FIRST differently."""
    differences = []
    if first.derived is not None and other.derived is not None:
        if other.derived.version != first.derived.version:
            differences.append(f"version {other.derived.version}, not {first.derived.version}")
    if other.golden != first.golden:
        differences.append(
            f"built on {other.golden.blueprint}/{other.golden.version},"
            f" not {first.golden.blueprint}/{first.golden.version}"
        )
    ours, theirs = _described(other), _described(first)
    for name in sorted(set(ours) | set(theirs)):
        if name not in ours:
            differences.append(
                f"it does not describe the background component {name}, which {first.alias} does"
            )
        elif name not in theirs:
            differences.append(
                f"it describes the background component {name}, which {first.alias} does not"
            )
        elif ours[name] != theirs[name]:
            differences.append(f"another settings file or other settings of {name}")
    return differences


def _overlay(catalog: Catalog) -> Iterator[Finding]:
    users: dict[str, list[tuple[str, Node]]] = {}
    for name, blueprint in sorted(catalog.blueprints.items()):
        for node in blueprint.nodes:
            if node.derived is None:
                continue
            where = f"{BLUEPRINTS}/{name}.yaml"
            users.setdefault(node.derived.name, []).append((where, node))
            if node.derived.name not in catalog.overlays:
                yield Finding(
                    where,
                    "overlay",
                    f"the derived image {node.derived.name} of the node {node.alias} has no"
                    f" overlay ({BLUEPRINTS}/{node.derived.name}/{OVERLAY})",
                )
    for derived, nodes in sorted(users.items()):
        first_where, first = nodes[0]
        for where, node in nodes[1:]:
            differences = _differences(first, node)
            if differences:
                yield Finding(
                    where,
                    "overlay",
                    f"the node {node.alias} describes the derived image {derived} differently"
                    f" from the node {first.alias} of {first_where}: {'; '.join(differences)}",
                )
    for derived in sorted(set(catalog.overlays) - set(users)):
        yield Finding(
            f"{BLUEPRINTS}/{derived}/{OVERLAY}", "overlay", "no node names this derived image"
        )


def _goldens(blueprint: Blueprint) -> Iterator[tuple[str, Golden]]:
    """Every golden image the description names, each with whose it is."""
    yield "the probe client", blueprint.probe_client
    for node in blueprint.nodes:
        yield f"the node {node.alias}", node.golden


def _golden(catalog: Catalog, table: GoldenImages) -> Iterator[Finding]:
    for name, blueprint in catalog.blueprints.items():
        for who, golden in _goldens(blueprint):
            if table.blueprint(golden.blueprint, golden.version) is not None:
                continue
            listed = table.blueprints.get(golden.blueprint)
            reason = (
                "it has no blueprint of that name"
                if listed is None
                else f"it lists {golden.blueprint} at the version {listed.version}"
            )
            yield Finding(
                f"{BLUEPRINTS}/{name}.yaml",
                "golden",
                f"the golden image of {who} is not in the golden images table: {reason}",
            )


def _aliases(catalog: Catalog) -> Iterator[Finding]:
    for name, blueprint in catalog.blueprints.items():
        for who, golden in _goldens(blueprint):
            for part, text in (("blueprint", golden.blueprint), ("version", golden.version)):
                if not alias_segment(text):
                    yield Finding(
                        f"{BLUEPRINTS}/{name}.yaml",
                        "aliases",
                        f"the golden image of {who}: its {part} is no segment of an alias: it"
                        " does not begin and end with a letter or a digit, or holds a character"
                        " other than printable ASCII without the space and the slash",
                    )


def _isolation(catalog: Catalog, table: GoldenImages) -> Iterator[Finding]:
    for version in catalog.scenarios:
        scenario = version.scenario
        blueprint = catalog.blueprints.get(scenario.blueprint)
        for node in blueprint.nodes if blueprint is not None else ():
            golden = table.blueprint(node.golden.blueprint, node.golden.version)
            # A golden image the table does not list is the rule golden's finding.
            if golden is not None and golden.type != scenario.isolation:
                yield Finding(
                    _scenario(version),
                    "isolation",
                    f"its isolation is {scenario.isolation}, but the node {node.alias} of the"
                    f" blueprint {scenario.blueprint} has a golden image of the type {golden.type}",
                )


def _faults(scenario: Scenario) -> Iterator[tuple[str, Step]]:
    """The scenario's fault primitive steps, each with its place."""
    for place, step in _placed(setup=scenario.setup, inject=scenario.inject):
        if isinstance(step, Step):
            yield place, step


def _available(catalog: Catalog, table: GoldenImages) -> Iterator[Finding]:
    for version in catalog.scenarios:
        for place, step in _faults(version.scenario):
            package = TOOLS.get(step.primitive)
            if package is not None and not table.everywhere(package):
                yield Finding(
                    _scenario(version),
                    "available",
                    f"{place}: {step.primitive} is not available: not every golden image"
                    f" carries {package}",
                )
            if step.primitive in LOAD_PRIMITIVES and OFFLINE_BUILD_PROFILE is None:
                yield Finding(
                    _scenario(version),
                    "available",
                    f"{place}: {step.primitive} is not available: no derived image can be"
                    " built yet, so no background component runs",
                )
            if step.primitive in UNSUPPORTED:
                yield Finding(
                    _scenario(version),
                    "available",
                    f"{place}: {step.primitive} is not available: no golden image has what"
                    " it needs yet",
                )


def _outright(step: Step, key: str) -> str | None:
    """The step's parameter KEY when it is a string that uses no scenario parameter."""
    value = step.params.get(key)
    return value if isinstance(value, str) and not placeholders(value) else None


def _text(value: Scalar) -> str:
    """VALUE written out, as a template writes it: a string as it is, any other as JSON."""
    return value if isinstance(value, str) else json.dumps(value)


def _number(value: Scalar) -> Decimal | None:
    """VALUE as a number: a number itself, or a text that writes one; None for any other."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return Decimal(value)
    # A float by its shortest text, so that 0.1 is the number the text 0.1 writes.
    text = repr(value) if isinstance(value, float) else value
    if _NUMBER.fullmatch(text) is None:
        return None
    try:
        return Decimal(text.strip())
    except ArithmeticError:
        return None


def _same(one: Scalar, other: Scalar) -> bool:
    """Whether ONE and OTHER are one value: the same text written out, or the same number."""
    if _text(one) == _text(other):
        return True
    first, second = _number(one), _number(other)
    return first is not None and second is not None and first == second


def _in_range(normal: Scalar, parameter: Range) -> bool:
    """Whether a value of the range is the same as NORMAL (`_same`)."""
    number = _number(normal)
    # A range's values are whole numbers of at most sixteen digits.
    if number is None or not number.is_finite() or number.adjusted() > _RANGE_DIGITS:
        return False
    if number != number.to_integral_value():
        return False
    return int(number) in parameter.candidates()


def _reaches(
    value: Scalar, normal: Scalar, parameters: Mapping[str, Choice | Range]
) -> bool | None:
    """Whether VALUE is NORMAL in some instance; None when there are too many to say."""
    if not isinstance(value, str):
        return _same(value, normal)
    used = tuple(dict.fromkeys(placeholders(value)))
    if not used:
        return _same(render_text(value, {}), normal)
    if value == f"${{{used[0]}}}":
        # One placeholder and nothing else: the parameter's value itself.
        parameter = parameters[used[0]]
        if isinstance(parameter, Range):
            return _in_range(normal, parameter)
        return any(_same(candidate, normal) for candidate in parameter.values)
    candidates = [parameters[name].candidates() for name in used]
    if math.prod(len(values) for values in candidates) > MAX_COMBINATIONS:
        return None
    return any(
        _same(render_text(value, dict(zip(used, combination, strict=True))), normal)
        for combination in product(*candidates)
    )


def _load_problem(step: Step, scenario: Scenario, blueprint: Blueprint) -> str | None:
    """What is wrong with a load or exhaustion primitive's step, if anything."""
    given = {key: _outright(step, key) for key in ("node", "component", "setting")}
    unnamed = [key for key, name in given.items() if name is None]
    if unnamed:
        return f"it must name its {', '.join(unnamed)} outright, as text without a parameter"
    node = blueprint.node(given["node"] or "")
    if node is None:
        return f"its node is no node of the blueprint {blueprint.name}"
    component = node.component(given["component"] or "")
    if component is None:
        return f"its component is no background component of the node {node.alias}"
    setting = given["setting"] or ""
    if setting not in component.settings:
        return f"its setting is no setting of the component {component.name}"
    value: JsonValue = step.params.get("value")
    if value is None or isinstance(value, dict | list):
        return "it must give a value: a string, a number or a boolean"
    reaches = _reaches(value, component.settings[setting], scenario.parameters)
    if reaches is None:
        return (
            f"its value has more than {MAX_COMBINATIONS} combinations of parameter values,"
            f" too many to compare with the normal value of {setting}"
        )
    if reaches:
        return (
            f"its value is the normal value of {setting}"
            if not (isinstance(value, str) and placeholders(value))
            else f"its value is, in an instance, the normal value of {setting}"
        )
    return None


def _load(catalog: Catalog) -> Iterator[Finding]:
    for version in catalog.scenarios:
        scenario = version.scenario
        blueprint = catalog.blueprints.get(scenario.blueprint)
        if blueprint is None:
            # The rule blueprint's finding.
            continue
        for place, step in _faults(scenario):
            if step.primitive not in LOAD_PRIMITIVES:
                continue
            problem = _load_problem(step, scenario, blueprint)
            if problem is not None:
                yield Finding(_scenario(version), "load", f"{place}: {step.primitive}: {problem}")


def _paths(catalog: Catalog) -> Iterator[Finding]:
    reached: dict[tuple[str, str], set[tuple[str, str]]] = {}
    for version in _newest(catalog):
        scenario = version.scenario
        if is_control(scenario.id):
            continue
        for _, step in _faults(scenario):
            component = _outright(step, "component")
            if step.primitive in LOAD_PRIMITIVES and component is not None:
                reached.setdefault((scenario.split, step.primitive), set()).add(
                    (component, scenario.blueprint)
                )
    for (split, primitive), pairs in sorted(reached.items()):
        components = len({component for component, _ in pairs})
        blueprints = len({blueprint for _, blueprint in pairs})
        if components < 2 or blueprints < 2:
            yield Finding(
                SCENARIOS,
                "paths",
                f"in the split {split}, {primitive} reaches {components} component(s) on"
                f" {blueprints} blueprint(s): it must reach at least two components on at"
                " least two blueprints",
            )


def _patchable(catalog: Catalog) -> Iterator[Finding]:
    for name, blueprint in catalog.blueprints.items():
        for node in blueprint.nodes:
            for entry in node.patchable_paths:
                problems = []
                refused = sorted(one for one in entry.directives or () if never(one))
                if refused:
                    problems.append(
                        f"its directives name what no patch may write: {', '.join(refused)}"
                    )
                if is_unit_file(entry.path):
                    problems.append("it is a unit of systemd, or a file of a unit's additions")
                elif in_command_place(entry.path):
                    problems.append(
                        "it lies in a place whose files are run, or name commands that are run"
                    )
                elif in_systemd_directory(entry.path):
                    problems.append("it lies in a directory of systemd's, named systemd")
                elif holds_command_place(entry.path):
                    problems.append(
                        "it holds a place whose files are run, or name commands that are run"
                    )
                elif holds_systemd_directory(entry.path):
                    problems.append("it holds a directory of systemd's")
                for problem in problems:
                    yield Finding(
                        f"{BLUEPRINTS}/{name}.yaml",
                        "patchable",
                        f"the node {node.alias}: the patchable path {entry.path}: {problem}",
                    )


def _written_problems(
    step: Step, parameters: Mapping[str, Choice | Range], blueprint: Blueprint
) -> Iterator[str]:
    """What is wrong with where a step that acts at a path it names acts, in every instance.

    Each thing is said once, however many instances have it.
    """
    node, path = step.params.get("node"), step.params.get("path")
    if not isinstance(node, str) or not isinstance(path, str):
        yield "it must give its node and its path, each as text"
        return
    used = tuple(dict.fromkeys((*placeholders(node), *placeholders(path))))
    # A parameter the scenario does not declare is its model's finding.
    if any(name not in parameters for name in used):
        return
    values = [parameters[name].candidates() for name in used]
    if math.prod(len(candidates) for candidates in values) > MAX_COMBINATIONS:
        yield (
            f"its node and its path have more than {MAX_COMBINATIONS} combinations of"
            " parameter values: they cannot all be checked"
        )
        return
    problems: dict[str, None] = {}
    for combination in product(*values):
        given = dict(zip(used, combination, strict=True))
        alias, where = render(node, given), render(path, given)
        if not isinstance(alias, str) or not isinstance(where, str):
            problems["its node or its path is, in an instance, no text"] = None
            continue
        described = blueprint.node(alias)
        if described is None:
            problems[f"its node is no node of the blueprint {blueprint.name}"] = None
        elif not is_path(where):
            problems["its path is no absolute path in its normal form"] = None
        elif not within(where, described.fault_write_paths):
            problems[
                f"its path is none of the fault write paths of the node {alias}, nor below one"
            ] = None
    yield from sorted(problems)


def _written(catalog: Catalog) -> Iterator[Finding]:
    for version in catalog.scenarios:
        scenario = version.scenario
        blueprint = catalog.blueprints.get(scenario.blueprint)
        if blueprint is None:
            # The rule blueprint's finding.
            continue
        for place, step in _faults(scenario):
            if step.primitive not in WRITERS:
                continue
            for problem in _written_problems(step, scenario.parameters, blueprint):
                yield Finding(
                    _scenario(version), "written", f"{place}: {step.primitive}: {problem}"
                )


@dataclass(frozen=True)
class _Term:
    """Something a ticket or an overlay must not hold.

    Attributes:
        what: How a finding names it.
        pattern: What finds it.
    """

    what: str
    pattern: re.Pattern[str]


def _anywhere(what: str, text: str) -> _Term:
    return _Term(what, re.compile(re.escape(text), re.IGNORECASE))


def _word(what: str, text: str) -> _Term:
    return _Term(what, re.compile(rf"(?<!\w){re.escape(text)}(?!\w)", re.IGNORECASE))


def _common_terms(catalog: Catalog) -> list[_Term]:
    """The terms of tickets and overlays alike: the names, scenario IDs and primitive names."""
    ids = sorted({version.scenario.id for version in catalog.scenarios})
    return [
        *(_anywhere(f"the string {name}", name) for name in NAMES),
        *(_word(f"the scenario ID {scenario_id}", scenario_id) for scenario_id in ids),
        *(_word(f"the fault primitive name {name}", name) for name in sorted(PRIMITIVES)),
    ]


def _labels_of(truths: Iterable[ScenarioVersion]) -> list[str]:
    """The labels the ground truths use, other than none and unknown."""
    used = {label for version in truths for label in version.ground_truth.labels()}
    return sorted(used - {NONE, UNKNOWN})


def _as_written(scenario: Scenario) -> str:
    """The ticket with ``${}`` for every placeholder: a parameter's name is no text of it."""
    used = dict.fromkeys(placeholders(scenario.ticket), "${}")
    return scenario.render_ticket(used)


def _instances(scenario: Scenario) -> list[str] | None:
    """The ticket as its instances read; None when they are too many.

    An instance's text has a value of each choice the ticket uses, in every
    combination, and the smallest value of each range.
    """
    used = tuple(dict.fromkeys(placeholders(scenario.ticket)))
    values: list[Sequence[Scalar]] = []
    for name in used:
        parameter = scenario.parameters[name]
        values.append(
            parameter.values if isinstance(parameter, Choice) else parameter.candidates()[:1]
        )
    if math.prod(len(candidates) for candidates in values) > MAX_COMBINATIONS:
        return None
    return [
        scenario.render_ticket(dict(zip(used, combination, strict=True)))
        for combination in product(*values)
    ]


def _ticket(catalog: Catalog) -> Iterator[Finding]:
    common = _common_terms(catalog)
    for version in catalog.scenarios:
        texts = [_as_written(version.scenario)]
        instances = _instances(version.scenario)
        if instances is None:
            yield Finding(
                _scenario(version),
                "ticket",
                f"the ticket has more than {MAX_COMBINATIONS} combinations of the values of"
                " its choices, too many to read",
            )
        else:
            texts += instances
        terms = [
            *common,
            *(
                _word(f"the label {label} of its ground truth", label)
                for label in _labels_of([version])
            ),
        ]
        for term in terms:
            if any(term.pattern.search(text) for text in texts):
                yield Finding(_scenario(version), "ticket", f"the ticket holds {term.what}")


def _leakage(catalog: Catalog) -> Iterator[Finding]:
    terms = [
        *_common_terms(catalog),
        *(_anywhere(f"the ground truths' field name {name}", name) for name in FIELDS),
        *(
            _word(f"the label {label}, which a ground truth uses", label)
            for label in _labels_of(catalog.scenarios)
            if "." in label  # a label of one part is a common word
        ),
    ]
    for name, overlay in sorted(catalog.overlays.items()):
        for path in overlay.paths():
            inside = path.relative_to(overlay.root).as_posix()
            where = f"{BLUEPRINTS}/{name}/{OVERLAY}/{inside}"
            if ".git" in inside.lower().split("/"):
                yield Finding(where, "leakage", "its path has a .git component")
            for term in terms:
                if term.pattern.search(inside):
                    yield Finding(where, "leakage", f"its path holds {term.what}")
            try:
                text = path.read_bytes().decode("utf-8", errors="replace")
            except OSError as exc:
                yield Finding(where, "leakage", f"cannot be read ({type(exc).__name__})")
                continue
            for term in terms:
                match = term.pattern.search(text)
                if match is not None:
                    line = text.count("\n", 0, match.start()) + 1
                    yield Finding(where, "leakage", f"line {line} holds {term.what}")


def _categories(catalog: Catalog, registry: Mapping[str, ToolView]) -> Iterator[Finding]:
    known = set(catalog.taxonomy.names())
    for name, tool in registry.items():
        for label in sorted(set(tool.categories) - known):
            yield Finding(
                TAXONOMY,
                "categories",
                f"the tool {name} names the label {label}, which is not in the taxonomy",
            )


def _action_problems(
    tool: ToolView, args: Mapping[str, JsonValue], blueprint: Blueprint | None
) -> Iterator[str]:
    """What is wrong with the arguments of an action that names TOOL."""
    for name, value in sorted(args.items()):
        if name not in tool.arguments:
            # A key is shown when it has the form of an argument's name, and no other text.
            named = name if re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", name) else "of that name"
            yield f"has no argument {named}"
        elif tree_placeholders(value):
            continue
        else:
            given = render(value, {})
            problem = tool.problem(name, given)
            if problem is not None:
                yield f"{name}: {problem}"
            # A blueprint that is missing is the rule blueprint's finding.
            elif name == "node" and blueprint is not None and blueprint.node(str(given)) is None:
                yield "node: is no node of the scenario's blueprint"


def _actions(catalog: Catalog, registry: Mapping[str, ToolView]) -> Iterator[Finding]:
    for version in catalog.scenarios:
        truth = version.ground_truth
        blueprint = catalog.blueprints.get(version.scenario.blueprint)
        for place, action in (
            *((f"acceptable.{at}", one) for at, one in enumerate(truth.actions.acceptable)),
            *((f"then_required.{at}", one) for at, one in enumerate(truth.actions.then_required)),
            *((f"harmful.{at}", one) for at, one in enumerate(truth.actions.harmful)),
        ):
            tool = registry.get(action.tool)
            if tool is None:
                problems = ["is no tool of the tool registry"]
            elif tool.forbidden or not tool.mutating:
                kind = "forbidden" if tool.forbidden else "read-only"
                problems = [f"is {kind}: an action is a call that changes its target"]
            else:
                problems = list(_action_problems(tool, action.args, blueprint))
            for problem in problems:
                yield Finding(_truth(version), "actions", f"{place}: {action.tool} {problem}")


def _step_problems(
    step: Probe | Step,
    view: StepView,
    parameters: Mapping[str, Choice | Range],
    blueprint: Blueprint | None,
    table: GoldenImages,
    whose: str,
) -> Iterator[str]:
    """What is wrong with the parameters of a step the library has, in every instance.

    Each thing is said once, however many instances have it. A node is
    named: it is one of the blueprint's own.
    """
    used = tuple(dict.fromkeys(step.placeholders()))
    # A parameter the scenario does not declare is its model's or the rule templates'.
    if any(name not in parameters for name in used):
        return
    values = [parameters[name].candidates() for name in used]
    if math.prod(len(candidates) for candidates in values) > MAX_COMBINATIONS:
        yield (
            f"its parameters have more than {MAX_COMBINATIONS} combinations of values:"
            " they cannot all be checked"
        )
        return
    problems: dict[str, None] = {}
    aliases: dict[str, None] = {}
    for combination in product(*values):
        given = step.render(dict(zip(used, combination, strict=True)))
        wrong = view.problem(given)
        problems.update(dict.fromkeys(wrong))
        if not wrong and isinstance(given.get("node"), str):
            aliases[str(given["node"])] = None
    if problems:
        yield "; ".join(sorted(problems))
    # A blueprint that is missing is the rule blueprint's finding.
    if blueprint is None:
        return
    for alias in sorted(aliases):
        node = blueprint.node(alias)
        if node is None:
            yield f"node: is no node of {whose}"
            continue
        golden = table.blueprint(node.golden.blueprint, node.golden.version)
        # A golden image the table does not list is the rule golden's finding.
        if view.service is not None and golden is not None and not golden.carries(view.service):
            yield (
                f"the golden image of the node {alias} does not carry {view.service},"
                " the service it acts on"
            )


def _params(catalog: Catalog, library: Library, table: GoldenImages) -> Iterator[Finding]:
    for name, described in catalog.blueprints.items():
        for place, probe in _placed(health=described.health):
            view = library.view(probe)
            if view is not None and isinstance(probe, Probe):
                for problem in _step_problems(probe, view, {}, described, table, "the blueprint"):
                    yield Finding(
                        f"{BLUEPRINTS}/{name}.yaml", "params", f"{place}: {probe.probe}: {problem}"
                    )
    for version in catalog.scenarios:
        scenario, truth = version.scenario, version.ground_truth
        blueprint = catalog.blueprints.get(scenario.blueprint)
        placed = (
            *(
                (_scenario(version), place, step)
                for place, step in _placed(
                    preconditions=scenario.preconditions,
                    setup=scenario.setup,
                    inject=scenario.inject,
                    confirm=scenario.confirm,
                )
            ),
            *(
                (_truth(version), place, step)
                for place, step in _placed(
                    verification=truth.verification, collateral=truth.collateral
                )
            ),
        )
        for path, place, step in placed:
            view = library.view(step)
            if view is None:
                continue
            name = step.primitive if isinstance(step, Step) else step.probe
            for problem in _step_problems(
                step, view, scenario.parameters, blueprint, table, "the scenario's blueprint"
            ):
                yield Finding(path, "params", f"{place}: {name}: {problem}")


def _instances_of(
    steps: Sequence[Probe | Step], parameters: Mapping[str, Choice | Range]
) -> Iterator[tuple[dict[str, JsonValue], ...]] | None:
    """The parameters of STEPS together, in every instance of the scenario.

    None when they have more than `MAX_COMBINATIONS` combinations of
    parameter values. A step that uses a parameter the scenario does not
    declare is its model's finding, or the rule templates': there is no
    instance then.
    """
    used = tuple(dict.fromkeys(name for step in steps for name in step.placeholders()))
    if any(name not in parameters for name in used):
        return iter(())
    values = [parameters[name].candidates() for name in used]
    if math.prod(len(candidates) for candidates in values) > MAX_COMBINATIONS:
        return None
    return (
        tuple(step.render(dict(zip(used, combination, strict=True))) for step in steps)
        for combination in product(*values)
    )


def _phases(version: ScenarioVersion) -> Iterator[tuple[str, str, tuple[Probe, ...]]]:
    """Each phase that has probes: the file it is in, its name and its probes."""
    scenario, truth = version.scenario, version.ground_truth
    yield _scenario(version), "preconditions", scenario.preconditions
    yield _scenario(version), "confirm", scenario.confirm
    yield _truth(version), "verification", truth.verification
    yield _truth(version), "collateral", truth.collateral


def _endpoint_problems(
    probe: Probe, view: StepView, parameters: Mapping[str, Choice | Range], blueprint: Blueprint
) -> Iterator[str]:
    """What is wrong with the endpoints a probe asks, in every instance; each thing once."""
    problems: dict[str, None] = {}
    # A step with too many combinations is the rule params' finding.
    for (given,) in _instances_of((probe,), parameters) or ():
        node = blueprint.node(str(given.get("node")))
        # A node that is none is the rule params' finding.
        for asked in view.endpoints(given) if node is not None else ():
            found = node.endpoint(asked.name) if node is not None else None
            if found is None:
                problems["it asks an endpoint that its node does not declare"] = None
            elif asked.http and found.scheme == "tcp":
                problems[f"it speaks HTTP, and the endpoint {found.name} is a tcp one"] = None
            elif asked.keeps_nothing and not found.keeps_nothing:
                problems[
                    f"it must leave nothing in the application, and the endpoint {found.name}"
                    " does not say that it keeps nothing"
                ] = None
    yield from problems


def _endpoints(catalog: Catalog, library: Library, table: GoldenImages) -> Iterator[Finding]:
    placed: list[tuple[str, str, Probe, Mapping[str, Choice | Range], Blueprint | None]] = []
    for name, described in catalog.blueprints.items():
        for at, probe in enumerate(described.health):
            placed.append((f"{BLUEPRINTS}/{name}.yaml", f"health.{at}", probe, {}, described))
    for version in catalog.scenarios:
        scenario = version.scenario
        blueprint = catalog.blueprints.get(scenario.blueprint)
        for path, phase, probes in _phases(version):
            for at, probe in enumerate(probes):
                placed.append((path, f"{phase}.{at}", probe, scenario.parameters, blueprint))
    for path, place, probe, parameters, blueprint in placed:
        view = library.view(probe)
        # A blueprint that is missing is the rule blueprint's finding.
        if view is None or blueprint is None:
            continue
        for problem in _endpoint_problems(probe, view, parameters, blueprint):
            yield Finding(path, "endpoints", f"{place}: {probe.probe}: {problem}")


def _phase(catalog: Catalog) -> Iterator[Finding]:
    placed: list[tuple[str, str, Probe]] = [
        (f"{BLUEPRINTS}/{name}.yaml", f"health.{at}", probe)
        for name, blueprint in catalog.blueprints.items()
        for at, probe in enumerate(blueprint.health)
    ]
    placed += [
        (path, f"{phase}.{at}", probe)
        for version in catalog.scenarios
        for path, phase, probes in _phases(version)
        for at, probe in enumerate(probes)
    ]
    for path, place, probe in placed:
        phase = place.split(".", 1)[0]
        if probe.probe in COMPARED and phase != "collateral":
            yield Finding(
                path, "phases", f"{place}: {probe.probe} stands only among the collateral probes"
            )
        if probe.probe == "http_roundtrip" and phase == "confirm":
            yield Finding(
                path,
                "phases",
                f"{place}: {probe.probe} cannot expect a failure, so it confirms no fault",
            )


def _asked(catalog: Catalog, library: Library, table: GoldenImages) -> Iterator[Finding]:
    def asks(probe: Probe, given: Mapping[str, JsonValue]) -> str | None:
        view = library.view(probe)
        return None if view is None else view.asks(given)

    for version in _newest(catalog):
        scenario = version.scenario
        blueprint = catalog.blueprints.get(scenario.blueprint)
        if blueprint is None:
            # The rule blueprint's finding.
            continue
        health = Counter(asks(probe, probe.render({})) for probe in blueprint.health)
        for path, phase, probes in _phases(version):
            if phase == "collateral":
                continue
            instances = _instances_of(probes, scenario.parameters)
            if instances is None:
                yield Finding(
                    path,
                    "asked",
                    f"{phase}: its probes have more than {MAX_COMBINATIONS} combinations of"
                    " parameter values: they cannot all be compared with the health probes",
                )
                continue
            beyond: dict[int, None] = {}
            for instance in instances:
                left = health.copy()
                for at, (probe, given) in enumerate(zip(probes, instance, strict=True)):
                    asked = asks(probe, given)
                    # A node that is none is the rule params' finding.
                    if asked is None or blueprint.node(str(given.get("node"))) is None:
                        continue
                    left[asked] -= 1
                    if left[asked] < 0:
                        beyond[at] = None
            for at in sorted(beyond):
                yield Finding(
                    path,
                    "asked",
                    f"{phase}.{at}: {probes[at].probe} asks the target what no health probe of"
                    f" the blueprint {blueprint.name} asks, or asks it more often: what reaches"
                    " a target would tell its scenario",
                )


def _newest(catalog: Catalog) -> list[ScenarioVersion]:
    """The newest version of each scenario."""
    newest: dict[str, ScenarioVersion] = {}
    for version in catalog.scenarios:
        known = newest.get(version.scenario.id)
        if known is None or version.scenario.version > known.scenario.version:
            newest[version.scenario.id] = version
    return list(newest.values())


def _settle(catalog: Catalog) -> Iterator[Finding]:
    by_blueprint: dict[str, list[ScenarioVersion]] = {}
    for version in _newest(catalog):
        by_blueprint.setdefault(version.scenario.blueprint, []).append(version)
    for name, versions in by_blueprint.items():
        longest = max(version.scenario.settle_seconds for version in versions)
        for version in versions:
            if version.scenario.settle_seconds != longest:
                yield Finding(
                    _scenario(version),
                    "settle",
                    f"its settle_seconds is {version.scenario.settle_seconds}, and {longest} is"
                    f" the longest of the blueprint {name}: its scenarios have one",
                )


def _touch(one: str, other: str) -> bool:
    """Whether one of two paths is the other or lies below it."""
    return one == other or one.startswith(other + "/") or other.startswith(one + "/")


def _compared(catalog: Catalog, library: Library, table: GoldenImages) -> Iterator[Finding]:
    for version in catalog.scenarios:
        scenario, truth = version.scenario, version.ground_truth
        probes = [
            (f"collateral.{at}", probe, view)
            for at, probe in enumerate(truth.collateral)
            if (view := library.view(probe)) is not None and probe.probe in COMPARED
        ]
        for place, step in _faults(scenario):
            changing = library.view(step)
            if changing is None:
                continue
            for where, probe, comparing in probes:
                instances = _instances_of((step, probe), scenario.parameters)
                if instances is None:
                    yield Finding(
                        _truth(version),
                        "compared",
                        f"{where}: {probe.probe} and {place} have more than {MAX_COMBINATIONS}"
                        " combinations of parameter values: they cannot all be checked",
                    )
                elif any(
                    made.get("node") == asked.get("node")
                    and any(
                        _touch(file, path)
                        for file in changing.files(made)
                        for path in comparing.files(asked)
                    )
                    for made, asked in instances
                ):
                    yield Finding(
                        _truth(version),
                        "compared",
                        f"{where}: {probe.probe} compares a path that {place}"
                        f" ({step.primitive}) changes, or one above or below it",
                    )


def _texts(
    value: JsonValue, parameters: Mapping[str, Choice | Range]
) -> Iterator[Iterator[str] | None]:
    """Each text in VALUE, at any depth, as it reads in every instance, an object's keys too.

    None for a text with more than `MAX_COMBINATIONS` combinations of
    parameter values. A parameter that the scenario does not declare is its
    model's finding: there is no instance then.
    """
    if isinstance(value, dict):
        for key, item in value.items():
            yield iter((key,))  # no template
            yield from _texts(item, parameters)
    elif isinstance(value, list):
        for item in value:
            yield from _texts(item, parameters)
    elif isinstance(value, str):
        used = tuple(dict.fromkeys(placeholders(value)))
        if any(name not in parameters for name in used):
            return
        whole = len(used) == 1 and value == f"${{{used[0]}}}"
        if whole and isinstance(parameters[used[0]], Range):
            return  # a number, and no text
        values = [parameters[name].candidates() for name in used]
        if math.prod(len(candidates) for candidates in values) > MAX_COMBINATIONS:
            yield None
        else:
            yield (
                render_text(value, dict(zip(used, combination, strict=True)))
                for combination in product(*values)
            )


def _traces(catalog: Catalog, library: Library, table: GoldenImages) -> Iterator[Finding]:
    many = f"have a text with more than {MAX_COMBINATIONS} combinations of parameter values"
    for version in catalog.scenarios:
        for place, step in _faults(version.scenario):
            said: set[str] = set()
            for texts in _texts(dict(step.params), version.scenario.parameters):
                said |= (
                    {f"{many}: they cannot all be read"}
                    if texts is None
                    else {f"hold {one}" for text in texts for one in library.tells(text)}
                )
            for one in sorted(said):
                yield Finding(
                    _scenario(version), "traces", f"{place}: {step.primitive}: its parameters {one}"
                )


def _checked_nodes(probes: Iterable[Probe], parameters: Mapping[str, Choice | Range]) -> set[str]:
    """The nodes that `NGINX_CHECK` among PROBES is asked of, in any instance."""
    return {
        str(given.get("node"))
        for probe in probes
        if probe.probe == NGINX_CHECK
        for (given,) in _instances_of((probe,), parameters) or ()
    }


def _checkable(blueprint: Blueprint, alias: str) -> bool:
    """Whether the node has one nginx path, whose validator is nginx's test."""
    node = blueprint.node(alias)
    # A node that is none is the rule params' finding.
    nginx = [entry for entry in node.patchable_paths if entry.format == "nginx"] if node else []
    return node is None or (
        len(nginx) == 1 and tuple(nginx[0].validator or ())[:2] == ("nginx", "-t")
    )


def _opens(step: Step, parameters: Mapping[str, Choice | Range], nodes: set[str]) -> bool:
    """Whether `permissions.break` lets someone else write on one of NODES, in any instance."""
    # A step with too many combinations is the rule params' finding.
    for (given,) in _instances_of((step,), parameters) or ():
        mode = given.get("mode")
        try:
            wide = mode is not None and int(str(mode), 8) & OPENS != 0
        except ValueError:
            # A mode that is none is the rule params' finding.
            wide = False
        owned = given.get("uid") is not None or given.get("gid") is not None
        if str(given.get("node")) in nodes and (wide or owned):
            return True
    return False


def _needs_nginx(probe: Probe, given: Mapping[str, JsonValue], alias: str) -> bool:
    """Whether PROBE passes on the node ALIAS only while nginx runs there."""
    if given.get("node") != alias:
        return False
    if probe.probe == "unit_state":
        return given.get("unit") == NGINX_UNIT and given.get("state") == "active"
    return probe.probe in HTTP_PROBES and given.get("error") is None


def _nginx(catalog: Catalog) -> Iterator[Finding]:
    told = "one patchable path of the format nginx whose validator begins with nginx -t"
    for name, blueprint in catalog.blueprints.items():
        for alias in sorted(_checked_nodes(blueprint.health, {})):
            if not _checkable(blueprint, alias):
                yield Finding(
                    f"{BLUEPRINTS}/{name}.yaml",
                    "nginx",
                    f"health: {NGINX_CHECK} needs {told} on the node {alias}",
                )
    for version in catalog.scenarios:
        scenario = version.scenario
        described = catalog.blueprints.get(scenario.blueprint)
        if described is None:
            # The rule blueprint's finding.
            continue
        checked = _checked_nodes(described.health, {})
        for path, phase, probes in _phases(version):
            nodes = _checked_nodes(probes, scenario.parameters)
            checked |= nodes
            for alias in sorted(nodes):
                if not _checkable(described, alias):
                    yield Finding(
                        path, "nginx", f"{phase}: {NGINX_CHECK} needs {told} on the node {alias}"
                    )
            if phase != "verification" or not nodes:
                continue
            # Probes with too many combinations are the rule asked's finding.
            if any(
                not any(
                    _needs_nginx(probe, given, str(own.get("node")))
                    for probe, given in zip(probes, instance, strict=True)
                )
                for instance in _instances_of(probes, scenario.parameters) or ()
                for check, own in zip(probes, instance, strict=True)
                if check.probe == NGINX_CHECK
            ):
                yield Finding(
                    path,
                    "nginx",
                    f"{phase}: {NGINX_CHECK} passes with nginx stopped, and no probe beside it"
                    " passes only while nginx runs",
                )
        for place, step in _faults(scenario):
            if (
                checked
                and step.primitive == "permissions.break"
                and _opens(step, scenario.parameters, checked)
            ):
                yield Finding(
                    _scenario(version),
                    "nginx",
                    f"{place}: {step.primitive} sets an owner, a group or a mode that lets the"
                    f" group or others write, on a node that {NGINX_CHECK} is asked of: nginx's"
                    " test could make files there",
                )


RULES: tuple[Callable[[Catalog], Iterator[Finding]], ...] = (
    _split,
    _blueprint,
    _names,
    _templates,
    _control,
    _probes,
    _labels,
    _overlay,
    _aliases,
    _load,
    _paths,
    _patchable,
    _written,
    _ticket,
    _leakage,
    _phase,
    _settle,
    _nginx,
)
# The rules that compare the catalog with the golden images table.
TABLE_RULES: tuple[Callable[[Catalog, GoldenImages], Iterator[Finding]], ...] = (
    _golden,
    _isolation,
    _available,
)
# The rules that compare the catalog with the tool registry.
REGISTRY_RULES: tuple[Callable[[Catalog, Mapping[str, ToolView]], Iterator[Finding]], ...] = (
    _categories,
    _actions,
)


# The rules that compare the catalog with the library of fault primitives and probes.
LIBRARY_RULES: tuple[Callable[[Catalog, Library, GoldenImages], Iterator[Finding]], ...] = (
    _params,
    _endpoints,
    _asked,
    _compared,
    _traces,
)


def lint_catalog(
    catalog: Catalog,
    registry: Mapping[str, ToolView],
    library: Library,
    table: GoldenImages,
) -> list[Finding]:
    """Every finding of the rules in a loaded catalog.

    Args:
        catalog: The catalog.
        registry: The tools of the tool registry by name, as the lint sees them.
        library: The fault primitives and probes, as the lint sees them.
        table: The golden images table.

    Returns:
        The findings, sorted by path, rule and message; empty when the
        catalog satisfies every rule.
    """
    found = {finding for rule in RULES for finding in rule(catalog)}
    found |= {finding for rule in TABLE_RULES for finding in rule(catalog, table)}
    found |= {finding for rule in REGISTRY_RULES for finding in rule(catalog, registry)}
    found |= {finding for rule in LIBRARY_RULES for finding in rule(catalog, library, table)}
    return sorted(found)


def lint(
    root: Path,
    registry: Mapping[str, ToolView],
    library: Library,
    table: GoldenImages | None = None,
) -> list[Finding]:
    """Load the catalog checkout at ROOT and check it.

    Args:
        root: The catalog's root.
        registry: The tools of the tool registry by name, as the lint sees
            them. The lint reads no registry itself: its caller does.
        library: The fault primitives and probes, as the lint sees them.
            The lint imports no library itself: its caller does.
        table: The golden images table; None for the release's own
            (`potka_core.images.load_table`).

    Returns:
        The findings, sorted by path, rule and message: the loader's when a
        file cannot be loaded (rule ``format``), else the rules'.

    Raises:
        OSError: TABLE is None and the release's table cannot be read.
        pydantic.ValidationError: TABLE is None and the release's file is
            not a table.
    """
    if table is None:
        table = load_table()
    try:
        catalog = load_catalog(root)
    except CatalogError as exc:
        return sorted({Finding(path, "format", reason) for path, reason in exc.problems})
    return lint_catalog(catalog, registry, library, table)
