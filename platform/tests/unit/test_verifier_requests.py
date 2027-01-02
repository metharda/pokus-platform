"""What the verifier reads of a request, and what it takes for none."""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from typing import Any

import pytest
from potka_core.bodies import read
from potka_incus import client as incus
from potka_incus.fake import URL
from potka_primitives.context import Check, Endpoint
from potka_primitives.errors import Refusal
from potka_testing.fake_incus import lab
from potka_testing.verifier import KEY, OF_A_PHASE, UNIT, body, node, run, step
from potka_verifier.app import ROUTES
from potka_verifier.requests import (
    Asked,
    Captures,
    Compares,
    Polls,
    Prepared,
    Settled,
    Step,
)

type Change = Callable[[dict[str, Any]], object]
CHECK = {"argv": ["nginx", "-t", "-q"], "uid": 33, "gid": 33}


def polls(**more: Any) -> dict[str, Any]:
    return body("resolution-poll/start", **more)


def read_as[M: Asked](model: type[M], sent: dict[str, Any]) -> M | None:
    return read(model, json.dumps(sent).encode())


def test_a_run_becomes_the_library_s_own_view_of_it() -> None:
    web = node("b-web-1", "10.0.0.2", validator=CHECK)
    web["endpoints"]["cache"] = {"scheme": "tcp", "port": 6379, "path": None}
    made = read_as(Settled, body(run=run(nodes={"web": web, "db": node("b-db-1", "fd42::3")})))
    assert made is not None
    with incus.Incus(URL, "bench", transport=lab().transport("bench")) as client:
        targets = made.run.targets(client)
    assert targets.aliases() == ("web", "db")
    assert (targets.node("web").address, targets.node("db").address) == ("10.0.0.2", "fd42::3")
    assert targets.node("web").endpoint("site") == Endpoint("http", 80, "/")
    assert targets.node("web").endpoint("cache") == Endpoint("tcp", 6379, None)
    assert targets.node("web").check == Check(("nginx", "-t", "-q"), 33, 33)
    with pytest.raises(Refusal, match="not_described"):
        _ = targets.node("db").check
    assert targets.node("web")._instance == "b-web-1"
    assert targets.probe_client()._instance == "b-probe-1"
    assert targets._probe_key == bytes.fromhex(KEY)
    # Neither the key nor what is asked is a text that an error or a log line would show.
    assert KEY not in repr(made) and UNIT not in repr(made) and "unit_state" not in repr(made)


def test_a_probe_is_the_library_s_own() -> None:
    made = read_as(Settled, body())
    assert made is not None
    (asked,) = made.probes
    probe, params = asked.made()
    assert (probe.name, params) == ("unit_state", probe.parameters(asked.params))


NOT_A_RUN: dict[str, Change] = {
    "no nodes": lambda r: r.update(nodes={}),
    "an instance twice": lambda r: r["nodes"]["web"].update(instance="b-db-1"),
    "the probe client is a node": lambda r: r.update(probe_client="b-db-1"),
    "an address twice": lambda r: r["nodes"]["web"].update(address="10.0.0.3"),
    "an address that is none": lambda r: r["nodes"]["web"].update(address="web"),
    "an address in another form": lambda r: r["nodes"]["web"].update(address="2001:DB8::12"),
    "the probe client's own address": lambda r: r["nodes"]["web"].update(address="127.0.0.1"),
    "the same in the other family": lambda r: r["nodes"]["web"].update(address="::1"),
    "no one's address": lambda r: r["nodes"]["web"].update(address="::"),
    "everyone's address": lambda r: r["nodes"]["web"].update(address="255.255.255.255"),
    "an address of many": lambda r: r["nodes"]["web"].update(address="224.0.0.1"),
    "another node's in the other family": lambda r: r["nodes"]["web"].update(
        address="::ffff:10.0.0.3"
    ),
    "the same as Python writes it": lambda r: r["nodes"]["web"].update(address="::ffff:a00:3"),
    "no address": lambda r: r["nodes"]["web"].update(address=None),
    "a name no instance has": lambda r: r["nodes"]["web"].update(instance="../b-web-1"),
    "a probe client that is none": lambda r: r.update(probe_client="a b"),
    "an alias that is none": lambda r: r["nodes"].update({"Web-1": node("b-x", "10.0.0.9")}),
    "another kind": lambda r: r["nodes"]["web"].update(kind="vm"),
    "a node with more": lambda r: r["nodes"]["web"].update(role="the broken one"),
    "a service that is none": lambda r: r["nodes"]["web"].update(services=["nginx"]),
    "a component that is none": lambda r: r["nodes"]["web"].update(components=["A b"]),
    "an http endpoint without a path": lambda r: r["nodes"]["web"]["endpoints"]["site"].update(
        path=None
    ),
    "a tcp endpoint with a path": lambda r: r["nodes"]["web"]["endpoints"]["site"].update(
        scheme="tcp"
    ),
    "a path with a space": lambda r: r["nodes"]["web"]["endpoints"]["site"].update(path="/a b"),
    "a port of none": lambda r: r["nodes"]["web"]["endpoints"]["site"].update(port=0),
    "a port of more": lambda r: r["nodes"]["web"]["endpoints"]["site"].update(port=65_536),
    "an endpoint of no name": lambda r: r["nodes"]["web"]["endpoints"].update(
        {"Site": {"scheme": "tcp", "port": 1, "path": None}}
    ),
    "a check that is root's": lambda r: r["nodes"]["web"].update(validator={**CHECK, "uid": 0}),
    "a user beyond any": lambda r: r["nodes"]["web"].update(validator={**CHECK, "uid": 2**31}),
    "a group beyond any": lambda r: r["nodes"]["web"].update(validator={**CHECK, "gid": 2**31}),
    "a check that is another program": lambda r: r["nodes"]["web"].update(
        validator={**CHECK, "argv": ["sh", "-c", "nginx -t"]}
    ),
    "a key too short": lambda r: r.update(probe_key=KEY[:-2]),
    "a key in another form": lambda r: r.update(probe_key=KEY.upper()),
    "a run with more": lambda r: r.update(scenario="001"),
}


@pytest.mark.parametrize("case", sorted(NOT_A_RUN))
def test_what_is_no_run_is_none(case: str) -> None:
    sent = copy.deepcopy(body())
    assert read_as(Settled, sent) is not None
    NOT_A_RUN[case](sent["run"])
    assert read_as(Settled, sent) is None


WRONG_STEPS = {
    "a probe the library has not": step("no_such"),
    "a fault": {
        "probe": "systemd.action",
        "params": {"node": "web", "unit": UNIT, "action": "stop"},
    },
    "a parameter it has not": step(more=1),
    "a value that is none": step(state="odd"),
    "a node the run has not": step(node="cache"),
    "a step with more": {**step(), "title": "it runs"},
    "an endpoint the node has not": {
        "probe": "tcp_connect",
        "params": {"node": "web", "endpoint": "gone"},
    },
    "an HTTP probe of a tcp endpoint": {
        "probe": "http_get",
        "params": {"node": "db", "endpoint": "store", "status": 200},
    },
    "a check where there is none": {
        "probe": "nginx_config_valid",
        "params": {"node": "web", "valid": True},
    },
    "a comparison without what was there": {
        "probe": "integrity",
        "params": {"node": "web", "paths": ["/etc/app"]},
    },
}


@pytest.mark.parametrize("case", sorted(WRONG_STEPS))
@pytest.mark.parametrize(
    ("phase", "key"),
    [
        ("preconditions", "probes"),
        ("preconditions", "health"),
        ("confirm", "probes"),
        ("confirm", "health"),
        ("final", "probes"),
        ("collateral", "probes"),
    ],
)
def test_every_probe_of_a_request_is_looked_at(phase: str, key: str, case: str) -> None:
    model = ROUTES[phase][0]  # type: ignore[index]
    assert read_as(model, body(phase, **{key: [step(), step()]})) is not None
    assert read_as(model, body(phase, **{key: [step(), WRONG_STEPS[case]]})) is None


@pytest.mark.parametrize("phase", sorted(ROUTES))
def test_a_request_has_a_time_and_something_to_ask(phase: str) -> None:
    model = ROUTES[phase][0]  # type: ignore[index]
    for wrong in (0, 86_401, "60", None):
        assert read_as(model, body(phase, timeout_s=wrong)) is None
    for key in {"probes", "health"} & OF_A_PHASE[phase].keys():
        # What decides is never nothing: before the fault the system's own probes do.
        may_be_empty = (phase, key) in {("preconditions", "probes"), ("confirm", "health")}
        assert (read_as(model, body(phase, **{key: []})) is not None) is may_be_empty
    for key in OF_A_PHASE[phase]:
        sent = body(phase)
        del sent[key]
        assert read_as(model, sent) is None, key


def test_a_probe_asks_what_the_description_of_its_node_has() -> None:
    web = node("b-web-1", "10.0.0.2", validator=CHECK)
    asked = [
        {"probe": "nginx_config_valid", "params": {"node": "web", "valid": True}},
        {"probe": "http_get", "params": {"node": "web", "endpoint": "site", "status": 200}},
        {"probe": "tcp_connect", "params": {"node": "db", "endpoint": "store"}},
        {"probe": "tcp_connect", "params": {"node": "web", "endpoint": "site"}},
    ]
    store = {"store": {"scheme": "tcp", "port": 5432, "path": None}}
    nodes = {"web": web, "db": node("b-db-1", "10.0.0.3", endpoints=store)}
    assert read_as(Settled, body(run=run(nodes=nodes), probes=asked)) is not None


def test_an_error_of_a_probe_says_nothing_of_it() -> None:
    for wrong in (step("no_such"), step(unit="no unit")):
        with pytest.raises(ValueError, match=r"^not a probe of the library$") as raised:
            Step(**wrong).made()
        assert raised.value.__cause__ is None and raised.value.__context__ is None


def test_a_path_that_is_captured_is_one_that_a_probe_can_compare() -> None:
    made = read_as(Captures, body("baseline", paths={"web": ["/etc/app", "/srv"], "db": []}))
    assert made is not None and made.paths == {"web": ("/etc/app", "/srv"), "db": ()}
    assert "/etc/app" not in repr(made)
    assert read_as(Captures, body("baseline", paths={})) is not None
    twice = {"web": ["/etc/app", "/etc/app"]}
    assert read_as(Captures, body("baseline", paths=twice)) is None
    for path in ("etc/app", "/", "/etc/../root", "/root", "/home/a", "/proc/1"):
        assert read_as(Captures, body("baseline", paths={"web": [path]})) is None, path
    assert read_as(Captures, body("baseline", paths={"cache": ["/etc/app"]})) is None


def test_the_time_to_settle_has_its_bounds() -> None:
    for seconds, whole in ((0, True), (3_600, True), (-1, False), (3_601, False)):
        assert (read_as(Settled, body(settle_s=seconds)) is not None) is whole


def test_a_poll_begins_or_goes_on_with_an_earlier_one() -> None:
    at = {"utc": "2027-01-02T10:00:00.000001Z", "monotonic_ns": 7}
    good: tuple[dict[str, Any], ...] = (
        {},
        {"first_round": 9},
        {"first_round": 9, "state": "resolved"},
        {"first_round": 9, "state": "relapsed", "held": at},
        {"first_round": 9, "held": at},
        {"health": []},
    )
    for more in good:
        assert read_as(Polls, polls(**more)) is not None, more
    wrong: tuple[dict[str, Any], ...] = (
        {"state": "resolved"},
        {"state": "relapsed"},
        {"held": at},
        {"first_round": 9, "held": {**at, "utc": "the site answers"}},
        {"first_round": 9, "held": {**at, "monotonic_ns": -1}},
        {"first_round": 9, "state": "resolved", "held": at},
        {"first_round": 0},
        {"state": "passed"},
        {"interval_s": 0},
        {"probes": []},
        {"health": [step("no_such")]},
    )
    for more in wrong:
        assert read_as(Polls, polls(**more)) is None, more


def test_what_both_ask_before_the_fault_they_must_expect_alike() -> None:
    def whole(probes: list[Any], health: list[Any]) -> bool:
        return read_as(Prepared, body("preconditions", probes=probes, health=health)) is not None

    def site(**more: Any) -> dict[str, Any]:
        params = {"node": "web", "endpoint": "site", "status": 200, **more}
        return {"probe": "http_get", "params": params}

    assert whole([step()], [step(), site()])
    assert whole([site(within_ms=3000)], [site()])
    assert whole([site(), site(status=503)], [site()])
    assert whole([site(within_ms=500)], [site(status=503)])
    for other in (site(status=503), site(body_contains="ok")):
        assert not whole([other], [site()])
        assert not whole([site()], [step(), other])


def test_what_is_compared_is_what_was_captured() -> None:
    file = {"kind": "file", "mode": 420, "uid": 0, "gid": 0, "size": 1, "sha256": "ab" * 32}
    baseline = {"trees": {"web": {"/etc/app": {"": file}}}, "services": {}}

    def compares(*paths: str, **more: Any) -> dict[str, Any]:
        asked = {"probe": "integrity", "params": {"node": "web", "paths": list(paths)}}
        return {"run": run(), "timeout_s": 60, "probes": [asked], "baseline": baseline, **more}

    made = read_as(Compares, compares("/etc/app"))
    assert made is not None and made.baseline.trees["web"]["/etc/app"][""].size == 1
    assert read_as(Compares, compares("/etc/app", "/srv")) is None
    assert read_as(Compares, compares("/etc/app", baseline={**baseline, "trees": {}})) is None
    other = {**baseline, "trees": {**baseline["trees"], "other": {}}}
    assert read_as(Compares, compares("/etc/app", baseline=other)) is None
    assert read_as(Compares, compares("/etc/app", probes=[step()])) is not None
    for wrong in ({}, {**baseline, "more": 1}, {**baseline, "trees": {"web": {"etc": {}}}}):
        assert read_as(Compares, compares("/etc/app", baseline=wrong)) is None
    # No capture gives a tree without its own entry, or a file without its digest.
    assert "/etc/app" not in repr(made) and "ab" * 32 not in repr(made)
    undone = {key: value for key, value in file.items() if key != "sha256"}
    for tree in ({}, {"a": file}, {"": undone}, {"": {**file, "kind": "directory"}}):
        sent = {**baseline, "trees": {"web": {"/etc/app": tree}}}
        assert read_as(Compares, compares("/etc/app", baseline=sent)) is None
