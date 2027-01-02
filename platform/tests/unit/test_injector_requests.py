"""What the injector reads of a request, and what it takes for none."""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from typing import Any

import pytest
from potka_core.bodies import read
from potka_injector.requests import Asked, Step
from potka_testing.injector import UNIT, body, node, step

type Change = Callable[[dict[str, Any]], object]


def asked(**more: Any) -> Asked:
    made = read(Asked, json.dumps(body(**more)).encode())
    assert made is not None
    return made


def nodes(**more: Any) -> dict[str, Any]:
    """A run whose node web has MORE."""
    return {"nodes": {"web": node("b-web-1", **more), "db": node("b-db-1")}}


def test_a_request_is_read_as_the_run_and_the_library_s_own_steps() -> None:
    made = asked(setup=[step(node="db", unit="app.service", action="start")])
    assert {alias: each.instance for alias, each in made.run.nodes.items()} == {
        "web": "b-web-1",
        "db": "b-db-1",
    }
    assert made.run.nodes["web"].fault_write_paths == ("/etc/app",)
    (prepares,), (fault,) = made.setup, made.inject
    primitive, params = prepares.made()
    assert (primitive.name, params.node) == ("systemd.action", "db")
    primitive, params = fault.made()
    assert (primitive.name, params) == ("systemd.action", primitive.parameters(fault.params))
    # A control run has no fault, and a system may need no preparation.
    assert asked(inject=[]).inject == ()


NOT_A_REQUEST: dict[str, Change] = {
    "a scenario's name": lambda b: b.update(scenario="001"),
    "no nodes": lambda b: (b["run"].update(nodes={}), b.update(otel={}, inject=[])),
    "no run": lambda b: b.pop("run"),
    "no time": lambda b: b.pop("timeout_s"),
    "a time of none": lambda b: b.update(timeout_s=0),
    "a time of more than a day": lambda b: b.update(timeout_s=86_401),
    "a time that is a text": lambda b: b.update(timeout_s="60"),
    "an alias that is none": lambda b: (
        b["run"]["nodes"].update({"Web-1": node("b-x-1")}),
        b["otel"].update({"Web-1": "a=b"}),
    ),
    "a name no instance has": lambda b: b["run"]["nodes"]["web"].update(instance="../b-web-1"),
    "an instance with a project": lambda b: b["run"]["nodes"]["web"].update(
        instance="b-web-1?project=default"
    ),
    "an instance twice": lambda b: b["run"]["nodes"]["web"].update(instance="b-db-1"),
    "another kind": lambda b: b["run"]["nodes"]["web"].update(kind="vm"),
    "a node with more": lambda b: b["run"]["nodes"]["web"].update(role="the broken one"),
    "no value for a node": lambda b: b["otel"].pop("db"),
    "a value for another node": lambda b: b["otel"].update(cache="a=b"),
    "a value of two lines": lambda b: b["otel"].update(web="a=b\nc=d"),
    "a value with a space": lambda b: b["otel"].update(web="a=b c"),
    "an empty value": lambda b: b["otel"].update(web=""),
    "a value too long": lambda b: b["otel"].update(web="a" * 1025),
    "a primitive the library has not": lambda b: b["inject"][0].update(primitive="no_such"),
    "a probe": lambda b: b["inject"][0].update(
        primitive="unit_state", params={"node": "web", "unit": UNIT, "state": "active"}
    ),
    "a parameter it has not": lambda b: b["inject"][0]["params"].update(more=1),
    "a parameter too few": lambda b: b["inject"][0]["params"].pop("unit"),
    "a step with more": lambda b: b["inject"][0].update(title="it stops"),
    "a fault on no node of the run": lambda b: b["inject"][0]["params"].update(node="cache"),
    "a preparation on no node of the run": lambda b: b.update(setup=[step(node="cache")]),
}


@pytest.mark.parametrize("case", sorted(NOT_A_REQUEST))
def test_what_is_no_request_is_none(case: str) -> None:
    sent = copy.deepcopy(body())
    assert read(Asked, json.dumps(sent).encode()) is not None
    NOT_A_REQUEST[case](sent)
    assert read(Asked, json.dumps(sent).encode()) is None


@pytest.mark.parametrize("key", ["readable_paths", "patchable_paths", "fault_write_paths"])
def test_a_path_is_absolute_and_in_its_normal_form(key: str) -> None:
    wrong = ("etc/app", "/", "/etc/../root", "/etc/app/", "//etc/app", "/etc//app", "/a\nb", "")
    for path in wrong:
        sent = json.dumps(body(run=nodes(**{key: ["/etc/app", path]}))).encode()
        assert read(Asked, sent) is None, path
    assert asked(run=nodes(**{key: ["/etc/app", "/srv/a b/ü"]}))
    assert asked(run=nodes(**{key: []}))


def test_a_text_that_is_none_and_a_number_out_of_its_bounds_are_not_read() -> None:
    write = {"path": "/etc/app/x", "content": "ü"}
    sent = json.dumps(
        body(inject=[{"primitive": "file.write", "params": {"node": "web", **write}}])
    )
    made = read(Asked, sent.encode())
    assert made is not None and len(made.digest()) == 64
    assert read(Asked, sent.replace("\\u00fc", "\\ud800").encode()) is None
    fills = {"node": "web", "path": "/etc/app/x", "percent": 2**60}
    assert (
        read(Asked, json.dumps(body(inject=[{"primitive": "disk.fill", "params": fills}])).encode())
        is None
    )


def test_an_error_of_a_step_says_nothing_of_it() -> None:
    for wrong in (step("no_such"), step(unit="no unit")):
        with pytest.raises(ValueError, match=r"^not a step of the library$") as raised:
            Step(**wrong).made()
        assert raised.value.__cause__ is None and raised.value.__context__ is None


def test_the_digest_is_of_all_but_the_time() -> None:
    first = asked()
    assert len(first.digest()) == 64
    assert asked(timeout_s=61).digest() == first.digest()
    # The order of the nodes is none; that of the steps is theirs.
    turned = {"nodes": dict(reversed(body()["run"]["nodes"].items()))}
    assert asked(run=turned).digest() == first.digest()
    two = [step(), step(action="start")]
    others = [
        asked(run=nodes(readable_paths=["/etc/app"])),
        asked(run=nodes(kind="virtual-machine")),
        asked(setup=[step()]),
        asked(inject=[]),
        asked(inject=two),
        asked(inject=two[::-1]),
        asked(otel={"web": "host.name=web,potka.run=2", "db": "host.name=db,potka.run=1"}),
    ]
    assert len({first.digest(), *(other.digest() for other in others)}) == len(others) + 1
