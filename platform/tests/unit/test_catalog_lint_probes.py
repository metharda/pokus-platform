"""The catalog lint's rules on what probes ask of a target, and where they may stand."""

from __future__ import annotations

import copy
import shutil
from collections.abc import Mapping
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from potka_core.catalog import lint as rules
from potka_core.catalog.lint import Library, StepView, lint
from potka_testing.fixture_catalog import copy_fixture, edit_yaml
from potka_testing.tool_views import LIBRARY, TOOLS
from pydantic import JsonValue

WEB = "blueprints/fixture-web.yaml"
STORE = "blueprints/fixture-store.yaml"
ONE = "scenarios/FIXTURE-001/1/scenario.yaml"
TRUTH = "scenarios/FIXTURE-001/1/ground_truth.yaml"
TWO = "scenarios/FIXTURE-002/1/scenario.yaml"
CONTROL = "scenarios/FIXTURE-CONTROL-000/1/scenario.yaml"
CONTROL_TRUTH = "scenarios/FIXTURE-CONTROL-000/1/ground_truth.yaml"
SITE = {"node": "web", "endpoint": "site"}
NGINX_RUNS = {"node": "web", "unit": "nginx.service", "state": "active"}


@pytest.fixture
def catalog(tmp_path: Path) -> Path:
    return copy_fixture(tmp_path / "catalog")


def found(root: Path, rule: str, library: Library = LIBRARY) -> list[tuple[str, str]]:
    """The findings of the rule RULE; there is no other."""
    findings = lint(root, TOOLS, library)
    assert {one.rule for one in findings} <= {rule}, findings
    return [(one.path, one.message) for one in findings]


def probe(name: str, **params: Any) -> dict[str, Any]:
    return {"probe": name, "params": params}


def add(root: Path, name: str, phase: str, *probes: dict[str, Any]) -> None:
    edit_yaml(root, name, lambda data: data[phase].extend(probes))


def put(root: Path, name: str, phase: str, *probes: dict[str, Any]) -> None:
    edit_yaml(root, name, lambda data: data.update({phase: list(probes)}))


def endpoint(root: Path, **changes: Any) -> None:
    edit_yaml(root, WEB, lambda data: data["nodes"][0]["endpoints"].append(changes))


KEEPS = {"name": "items", "scheme": "http", "port": 80, "path": "/items", "keeps_nothing": False}
RAW = {"name": "raw", "scheme": "tcp", "port": 9000, "path": None, "keeps_nothing": None}


# endpoints


def test_a_probe_asks_an_endpoint_its_node_declares(catalog: Path) -> None:
    missing = "it asks an endpoint that its node does not declare"
    add(catalog, WEB, "health", probe("tcp_connect", node="web", endpoint="gone"))
    add(catalog, TRUTH, "collateral", probe("http_get", node="web", endpoint="shop", status=200))
    assert found(catalog, "endpoints") == [
        (WEB, f"health.3: tcp_connect: {missing}"),
        (TRUTH, f"collateral.1: http_get: {missing}"),
    ]


def test_an_endpoint_is_checked_in_every_instance(catalog: Path) -> None:
    for section in ("shop", "blog"):
        endpoint(catalog, **(KEEPS | {"name": section, "path": f"/{section}"}))
    ask = probe("http_get", node="web", endpoint="${section}", status=200)
    add(catalog, TRUTH, "collateral", ask)
    missing = "collateral.1: http_get: it asks an endpoint that its node does not declare"
    assert found(catalog, "endpoints") == [(TRUTH, missing)]
    endpoint(catalog, **(KEEPS | {"name": "help", "path": "/help"}))
    assert found(catalog, "endpoints") == []


def test_a_probe_that_speaks_http_asks_no_tcp_endpoint_and_a_connection_asks_any(
    catalog: Path,
) -> None:
    endpoint(catalog, **RAW)
    add(
        catalog,
        TRUTH,
        "collateral",
        probe("tcp_connect", node="web", endpoint="raw"),
        probe("tcp_connect", node="web", endpoint="site"),
        probe("http_get", node="web", endpoint="raw", status=200),
        probe("http_redirect_chain", node="web", endpoint="raw", status=200),
        probe("http_roundtrip", node="web", send="site", read="raw", field="name"),
        probe("http_roundtrip", node="web", send="raw", read="site", field="name"),
    )
    tcp = "it speaks HTTP, and the endpoint raw is a tcp one"
    assert found(catalog, "endpoints") == [
        (TRUTH, f"collateral.3: http_get: {tcp}"),
        (TRUTH, f"collateral.4: http_redirect_chain: {tcp}"),
        (TRUTH, f"collateral.5: http_roundtrip: {tcp}"),
        (TRUTH, f"collateral.6: http_roundtrip: {tcp}"),
    ]


def test_what_is_posted_goes_to_an_endpoint_that_keeps_nothing(catalog: Path) -> None:
    endpoint(catalog, **KEEPS)
    add(
        catalog,
        TRUTH,
        "collateral",
        probe("http_post", node="web", endpoint="items", body="{}", status=201),
        probe("http_post", node="web", endpoint="site", body="{}", status=405),
        # A round trip leaves a value by design, and reading leaves nothing.
        probe("http_roundtrip", node="web", send="items", read="items", field="name"),
        probe("http_get", node="web", endpoint="items", status=200),
    )
    keeps = "it must leave nothing in the application, and the endpoint items does not say that"
    assert found(catalog, "endpoints") == [
        (TRUTH, f"collateral.1: http_post: {keeps} it keeps nothing")
    ]


# phases


@pytest.mark.parametrize("name", ["integrity", "file_unchanged"])
def test_what_is_compared_with_the_baseline_stands_only_in_collateral(
    catalog: Path, name: str
) -> None:
    for file, phase in (
        (WEB, "health"),
        (ONE, "preconditions"),
        (ONE, "confirm"),
        (TRUTH, "verification"),
        (TRUTH, "collateral"),
    ):
        add(catalog, file, phase, probe(name))
    said = f"{name} stands only among the collateral probes"
    without = Library(LIBRARY.primitives, {k: v for k, v in LIBRARY.probes.items() if k != name})
    assert found(catalog, "phases", without) == [
        (WEB, f"health.3: {said}"),
        (TRUTH, f"verification.3: {said}"),
        (ONE, f"confirm.2: {said}"),
        (ONE, f"preconditions.0: {said}"),
    ]


def test_a_round_trip_confirms_no_fault(catalog: Path) -> None:
    trip = probe("http_roundtrip", node="web", send="site", read="site", field="name")
    for file, phase in (
        (WEB, "health"),
        (CONTROL, "preconditions"),
        (CONTROL_TRUTH, "verification"),
        (CONTROL_TRUTH, "collateral"),
    ):
        add(catalog, file, phase, trip)
    assert found(catalog, "phases") == []
    add(catalog, CONTROL, "confirm", trip)
    said = "confirm.1: http_roundtrip cannot expect a failure, so it confirms no fault"
    assert found(catalog, "phases") == [(CONTROL, said)]


# asked


def beyond(place: str, name: str, blueprint: str = "fixture-web") -> str:
    return (
        f"{place}: {name} asks the target what no health probe of the blueprint {blueprint}"
        " asks, or asks it more often: what reaches a target would tell its scenario"
    )


@pytest.mark.parametrize(
    ("file", "phase", "at"),
    [(ONE, "preconditions", 0), (ONE, "confirm", 2), (TRUTH, "verification", 3)],
)
def test_a_phase_asks_nothing_that_the_health_probes_do_not(
    catalog: Path, file: str, phase: str, at: int
) -> None:
    more = probe("unit_state", node="web", unit="webapp.service", state="active")
    add(catalog, file, phase, more)
    assert found(catalog, "asked") == [(file, beyond(f"{phase}.{at}", "unit_state"))]
    # One line in the blueprint's health is the whole remedy.
    add(catalog, WEB, "health", more)
    assert found(catalog, "asked") == []


def test_collateral_may_ask_more(catalog: Path) -> None:
    more = probe("unit_state", node="web", unit="webapp.service", state="active")
    add(catalog, TRUTH, "collateral", more)
    assert found(catalog, "asked") == []


def test_what_is_expected_is_no_part_of_what_is_asked(catalog: Path) -> None:
    put(
        catalog,
        ONE,
        "confirm",
        probe("http_get", **SITE, error="no_connection"),
        probe("unit_state", node="web", unit="nginx.service", state="failed"),
    )
    put(
        catalog,
        TRUTH,
        "verification",
        probe("http_get", **SITE, status=200, body_contains="hello", within_ms=3000),
    )
    assert found(catalog, "asked") == []


@pytest.mark.parametrize(
    "changed",
    [{"within_ms": 1000}, {"host": "shop.example"}, {"host": "web"}],
)
def test_every_other_parameter_is_part_of_what_is_asked(
    catalog: Path, changed: dict[str, Any]
) -> None:
    put(catalog, ONE, "confirm", probe("http_get", **SITE, status=500, **changed))
    assert found(catalog, "asked") == [(ONE, beyond("confirm.0", "http_get"))]


def test_what_is_asked_twice_is_asked_twice_in_health_too(catalog: Path) -> None:
    twice = [probe("http_get", **SITE, status=200, body_contains=text) for text in ("a", "b")]
    put(catalog, TRUTH, "verification", *twice)
    assert found(catalog, "asked") == [(TRUTH, beyond("verification.1", "http_get"))]
    add(catalog, WEB, "health", probe("http_get", **SITE, status=200))
    assert found(catalog, "asked") == []


def test_what_never_reaches_the_target_may_stand_anywhere(catalog: Path) -> None:
    add(catalog, ONE, "preconditions", probe("disk_usage_below", node="web", percent=50))
    assert found(catalog, "asked") == []
    add(catalog, ONE, "preconditions", probe("inode_usage_below", node="web", percent=50))
    assert found(catalog, "asked") == [(ONE, beyond("preconditions.1", "inode_usage_below"))]


def test_what_is_asked_is_compared_in_every_instance(catalog: Path) -> None:
    ask = probe("unit_state", node="web", unit="${section}.service", state="active")
    add(catalog, ONE, "preconditions", ask)
    for section in ("shop", "blog"):
        unit = f"{section}.service"
        add(catalog, WEB, "health", probe("unit_state", node="web", unit=unit, state="active"))
    assert found(catalog, "asked") == [(ONE, beyond("preconditions.0", "unit_state"))]
    add(
        catalog, WEB, "health", probe("unit_state", node="web", unit="help.service", state="active")
    )
    assert found(catalog, "asked") == []


def test_two_probes_with_one_parameter_are_compared_together(catalog: Path) -> None:
    # x-a.service may be asked by either, but in no instance by both.
    def scenario(data: Any) -> None:
        data["parameters"]["which"] = {"type": "choice", "values": ["a", "x-a"]}
        data["preconditions"] = [
            probe("unit_state", node="web", unit=f"{unit}.service", state="active")
            for unit in ("${which}", "x-${which}")
        ]

    edit_yaml(catalog, ONE, scenario)
    for unit in ("a", "x-a", "x-x-a"):
        name = f"{unit}.service"
        add(catalog, WEB, "health", probe("unit_state", node="web", unit=name, state="active"))
    assert found(catalog, "asked") == []


def test_too_many_instances_together_are_a_finding(
    catalog: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ranged = {"type": "range", "min": 1, "max": 20}

    def scenario(data: Any) -> None:
        data["parameters"] |= {"one": dict(ranged), "two": dict(ranged)}
        data["preconditions"] = [
            probe("disk_usage_below", node="web", percent="${one}"),
            probe("disk_usage_below", node="web", percent="${two}"),
        ]

    edit_yaml(catalog, ONE, scenario)
    assert found(catalog, "asked") == []
    monkeypatch.setattr(rules, "MAX_COMBINATIONS", 399)
    assert found(catalog, "asked") == [
        (
            ONE,
            "preconditions: its probes have more than 399 combinations of parameter values:"
            " they cannot all be compared with the health probes",
        )
    ]


def test_only_the_version_that_is_run_is_compared(catalog: Path) -> None:
    more = probe("unit_state", node="web", unit="webapp.service", state="active")
    add(catalog, ONE, "preconditions", more)
    assert found(catalog, "asked") == [(ONE, beyond("preconditions.0", "unit_state"))]
    shutil.copytree(catalog / "scenarios/FIXTURE-001/1", catalog / "scenarios/FIXTURE-001/2")
    edit_yaml(
        catalog,
        "scenarios/FIXTURE-001/2/scenario.yaml",
        lambda data: data.update(version=2, preconditions=[]),
    )
    assert found(catalog, "asked") == []


# settle


def test_the_scenarios_of_a_blueprint_settle_for_one_time(catalog: Path) -> None:
    def said(own: int, longest: int, blueprint: str = "fixture-web") -> str:
        return (
            f"its settle_seconds is {own}, and {longest} is the longest of the blueprint"
            f" {blueprint}: its scenarios have one"
        )

    edit_yaml(catalog, CONTROL, lambda data: data.update(settle_seconds=0))
    assert found(catalog, "settle") == [(CONTROL, said(0, 5))]
    edit_yaml(catalog, CONTROL, lambda data: data.update(settle_seconds=7))
    assert found(catalog, "settle") == [(ONE, said(5, 7))]
    # An older version is not run any more; the newest one counts.
    newer = catalog / "scenarios/FIXTURE-001/2"
    shutil.copytree(catalog / "scenarios/FIXTURE-001/1", newer)
    edit_yaml(
        catalog,
        "scenarios/FIXTURE-001/2/scenario.yaml",
        lambda data: data.update(version=2, settle_seconds=7),
    )
    assert found(catalog, "settle") == []


# nginx


def needs(where: str) -> str:
    return (
        f"{where}: nginx_config_valid needs one patchable path of the format nginx whose"
        " validator begins with nginx -t on the node web"
    )


def checks() -> list[tuple[str, str]]:
    return [(WEB, needs("health")), (TRUTH, needs("verification")), (ONE, needs("confirm"))]


def test_nginx_is_tested_by_the_validator_of_its_one_path(catalog: Path) -> None:
    def without(data: Any) -> None:
        data["nodes"][0]["patchable_paths"][0] |= dict.fromkeys(
            ("validator", "validator_uid", "validator_gid")
        )

    kept = (catalog / WEB).read_bytes()
    edit_yaml(catalog, WEB, without)
    assert found(catalog, "nginx") == checks()
    (catalog / WEB).write_bytes(kept)

    # The probe runs nginx's test and no other program.
    def validated(data: Any, argv: list[str]) -> None:
        data["nodes"][0]["patchable_paths"][0]["validator"] = argv

    for other in (["/usr/sbin/nginx", "-t"], ["nginx"], ["nginx", "-s", "stop"]):
        edit_yaml(catalog, WEB, partial(validated, argv=other))
        assert found(catalog, "nginx") == checks()
        (catalog / WEB).write_bytes(kept)
    edit_yaml(catalog, WEB, lambda data: data["nodes"][0]["patchable_paths"].pop(0))
    assert found(catalog, "nginx") == checks()
    (catalog / WEB).write_bytes(kept)

    def second(data: Any) -> None:
        node = data["nodes"][0]
        node["allowed_read_paths"].append("/srv/nginx")
        first = copy.deepcopy(node["patchable_paths"][0])
        node["patchable_paths"].append(first | {"path": "/srv/nginx"})

    edit_yaml(catalog, WEB, second)
    assert found(catalog, "nginx") == checks()


def breaks(root: Path, phase: str = "setup", **params: Any) -> None:
    given = {"node": "web", "path": "/etc/nginx/sites-available"} | params
    step = {"primitive": "permissions.break", "params": given}
    edit_yaml(root, ONE, lambda data: data.update({phase: [*data[phase], step]}))


OPENED = (
    "permissions.break sets an owner, a group or a mode that lets the group or others write, on a"
    " node that nginx_config_valid is asked of: nginx's test could make files there"
)


@pytest.mark.parametrize(
    ("given", "opens"),
    [
        ({"mode": "600"}, False),
        ({"mode": "000"}, False),
        ({"mode": "755"}, False),
        ({"mode": "620"}, True),
        ({"mode": "602"}, True),
        ({"mode": "777"}, True),
        ({"uid": 0}, True),
        ({"uid": 33}, True),
        ({"gid": 33}, True),
        ({"mode": "600", "gid": 0}, True),
    ],
)
def test_no_fault_lets_nginx_s_test_make_a_file(
    catalog: Path, given: dict[str, Any], opens: bool
) -> None:
    breaks(catalog, "setup", **given)
    breaks(catalog, "inject", **given)
    wanted = [(ONE, f"inject.2: {OPENED}"), (ONE, f"setup.0: {OPENED}")]
    assert found(catalog, "nginx") == (wanted if opens else [])
    # The blueprint's health alone brings the test to the node.
    put(catalog, TRUTH, "verification", probe("http_get", **SITE, status=200))
    put(catalog, ONE, "confirm", probe("http_get", **SITE, error="no_connection"))
    assert found(catalog, "nginx") == (wanted if opens else [])
    # Without the test there is nothing to keep away from.
    edit_yaml(catalog, WEB, lambda data: data["health"].pop())
    assert found(catalog, "nginx") == []


def test_a_mode_is_read_in_every_instance_and_another_node_is_free(catalog: Path) -> None:
    def modes(data: Any) -> None:
        data["parameters"]["mode"] = {"type": "choice", "values": ["600", "666"]}

    edit_yaml(catalog, ONE, modes)
    breaks(catalog, mode="${mode}")
    assert found(catalog, "nginx") == [(ONE, f"setup.0: {OPENED}")]
    step = {"node": "db", "path": "/var/tmp/x", "mode": "666"}  # noqa: S108
    edit_yaml(catalog, ONE, lambda data: data["setup"].pop())
    edit_yaml(
        catalog,
        TWO,
        lambda data: data["setup"].append({"primitive": "permissions.break", "params": step}),
    )
    assert found(catalog, "nginx") == []


def test_another_node_of_the_same_blueprint_is_free_too(catalog: Path) -> None:
    def beside(data: Any) -> None:
        data["nodes"].append(copy.deepcopy(data["nodes"][0]) | {"alias": "other"})

    edit_yaml(catalog, WEB, beside)
    breaks(catalog, node="other", mode="666")
    assert found(catalog, "nginx") == []
    breaks(catalog, mode="666")
    assert found(catalog, "nginx") == [(ONE, f"setup.1: {OPENED}")]
    # And nginx running there says nothing of this node's.
    edit_yaml(catalog, ONE, lambda data: data["setup"].pop())
    valid = probe("nginx_config_valid", node="web", valid=True)
    put(
        catalog, TRUTH, "verification", valid, probe("unit_state", **NGINX_RUNS | {"node": "other"})
    )
    findings = [one for one in lint(catalog, TOOLS, LIBRARY) if one.rule != "asked"]
    assert [(one.path, one.rule) for one in findings] == [(TRUTH, "nginx")]


@pytest.mark.parametrize("node", [["web"], {"web": 1}, 5, True])
def test_a_node_that_is_no_name_is_a_finding_and_no_crash(catalog: Path, node: Any) -> None:
    breaks(catalog, node=node, mode="666")
    for name, more in (("http_get", {"status": 200}), ("nginx_config_valid", {"valid": True})):
        add(catalog, TRUTH, "verification", probe(name, **(SITE | {"node": node} | more)))
    findings = lint(catalog, TOOLS, LIBRARY)
    assert {(one.path, one.rule) for one in findings} >= {(ONE, "params"), (TRUTH, "params")}


def test_a_test_that_passes_with_nginx_stopped_needs_a_probe_that_does_not(
    catalog: Path,
) -> None:
    alone = (
        "verification: nginx_config_valid passes with nginx stopped, and no probe beside it"
        " passes only while nginx runs"
    )
    valid = probe("nginx_config_valid", node="web", valid=True)
    for beside in (
        (),
        (probe("unit_state", **(NGINX_RUNS | {"state": "inactive"})),),
        (probe("http_get", **SITE, error="no_connection"),),
        (probe("tcp_connect", **SITE),),
    ):
        put(catalog, TRUTH, "verification", valid, *beside)
        # A connection is asked beside the health probes here, which is another rule's.
        findings = [one for one in lint(catalog, TOOLS, LIBRARY) if one.rule != "asked"]
        assert [(one.path, one.message) for one in findings] == [(TRUTH, alone)]
    for beside in (
        (probe("unit_state", **NGINX_RUNS),),
        (probe("http_get", **SITE, status=200),),
    ):
        put(catalog, TRUTH, "verification", valid, *beside)
        assert found(catalog, "nginx") == []


# The views


def test_the_views_say_what_each_probe_asks() -> None:
    def asks(name: str, **params: Any) -> str | None:
        return LIBRARY.probes[name].asks(params)

    assert asks("http_get", **SITE, status=200) == asks("http_get", **SITE, error="broken")
    assert asks("http_get", **SITE, status=200) != asks("tcp_connect", **SITE)
    assert asks("http_get", **SITE, status=200, host="a") != asks("http_get", **SITE, status=200)
    chain = {"most": 3, "status": 200, "first": "/new"}
    assert asks("http_redirect_chain", **SITE, **chain) == asks(
        "http_redirect_chain", **SITE, most=3, cycle=True
    )
    assert asks("tcp_connect", **SITE, open=False) == asks("tcp_connect", **SITE)
    assert asks("pg_ready", node="db", ready=False) == asks("pg_ready", node="db")
    assert asks("redis_ping", node="db") != asks("pg_ready", node="db")
    # Nothing of it reaches the target, or its parameters do not fit.
    assert asks("disk_usage_below", node="web", percent=5) is None
    assert asks("http_get", **SITE) is None
    assert LIBRARY.probes["http_get"].endpoints({"node": "web"}) == ()
    # A fault asks nothing.
    fault: Mapping[str, JsonValue] = {"node": "web", "unit": "a.service", "action": "stop"}
    view = LIBRARY.primitives["systemd.action"]
    assert (view.problem(fault), view.asks(fault), view.endpoints(fault)) == ((), None, ())


def compares(place: str, name: str, step: str) -> tuple[str, str]:
    return TRUTH, f"{place}: {name} compares a path that {step} changes, or one above or below it"


@pytest.mark.parametrize(
    ("path", "compared", "meets"),
    [
        ("/etc/fixture-app/app.conf", ["/etc/fixture-app"], True),
        ("/etc/fixture-app/app.conf", ["/etc/fixture-app/app.conf"], True),
        ("/etc/fixture-app/app.conf", ["/etc/fixture-app/app.conf/x"], True),
        ("/etc/fixture-app/app.conf", ["/srv/a", "/etc/fixture-app"], True),
        ("/etc/fixture-app/app.conf", ["/etc/fixture-app/app.conf2", "/etc/fixture"], False),
    ],
)
def test_no_step_changes_what_is_compared(
    catalog: Path, path: str, compared: list[str], meets: bool
) -> None:
    write = {"primitive": "file.write", "params": {"node": "web", "path": path, "content": "x"}}
    whole = [probe("integrity", node="web", paths=compared)]
    alone = [probe("file_unchanged", node="web", path=one) for one in compared]
    for probes, at in ((whole, 0), (alone, len(compared) - 1)):
        put(catalog, TRUTH, "collateral", *probes)
        for phase, index in (("setup", 0), ("inject", 2)):
            edit_yaml(catalog, ONE, partial(only, phase, write))
            met = compares(f"collateral.{at}", probes[at]["probe"], f"{phase}.{index} (file.write)")
            assert found(catalog, "compared") == ([met] if meets else [])


def only(phase: str, step: dict[str, Any], data: Any) -> None:
    """Let STEP be the one step of PHASE that is added to the scenario's own two."""
    data.update(setup=[], inject=data["inject"][:2])
    data[phase].append(step)


def test_what_is_compared_is_checked_on_one_node_and_in_every_instance(catalog: Path) -> None:
    def parameters(data: Any) -> None:
        data["parameters"]["dir"] = {"type": "choice", "values": ["a", "b"]}
        path = "/etc/fixture-app/${dir}.conf"
        params = {"node": "web", "path": path, "content": "x"}
        data["setup"].append({"primitive": "file.write", "params": params})

    edit_yaml(catalog, ONE, parameters)
    met = [compares("collateral.0", "file_unchanged", "setup.0 (file.write)")]
    # One value of the parameter is enough, and one instance gives both steps the same.
    for path, wanted in (
        ("/etc/fixture-app/b.conf", met),
        ("/etc/fixture-app/c.conf", []),
        ("/etc/fixture-app/${dir}.conf", met),
        ("/etc/fixture-app/${dir}${dir}.conf", []),
    ):
        put(catalog, TRUTH, "collateral", probe("file_unchanged", node="web", path=path))
        assert found(catalog, "compared") == wanted, path

    def beside(data: Any) -> None:
        data["nodes"].append(copy.deepcopy(data["nodes"][0]) | {"alias": "other"})

    edit_yaml(catalog, WEB, beside)
    other = probe("integrity", node="other", paths=["/etc/fixture-app"])
    put(catalog, TRUTH, "collateral", other)
    assert found(catalog, "compared") == []


def test_a_step_and_a_probe_with_too_many_instances_together_are_a_finding(
    catalog: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rules, "MAX_COMBINATIONS", 3)

    def parameters(data: Any) -> None:
        for name in ("one", "two"):
            data["parameters"][name] = {"type": "choice", "values": ["a", "b"]}
        params = {"node": "web", "path": "/etc/fixture-app/${one}", "content": "x"}
        data["setup"].append({"primitive": "file.write", "params": params})

    edit_yaml(catalog, ONE, parameters)
    put(catalog, TRUTH, "collateral", probe("file_unchanged", node="web", path="/srv/${two}"))
    # The scenario's own fault has a parameter too.
    assert found(catalog, "compared") == [
        (
            TRUTH,
            f"collateral.0: file_unchanged and {place} have more than 3 combinations of parameter"
            " values: they cannot all be checked",
        )
        for place in ("inject.0", "setup.0")
    ]


def test_a_unit_that_is_disabled_changes_the_directory_of_its_links(catalog: Path) -> None:
    def disabled(action: str) -> None:
        params = {"node": "web", "unit": "nginx.service", "action": action}
        step = {"primitive": "systemd.action", "params": params}
        edit_yaml(catalog, ONE, lambda data: data.update(setup=[step]))

    unit = "/etc/systemd/system/fixture-app.service"
    put(catalog, TRUTH, "collateral", probe("integrity", node="web", paths=[unit]))
    disabled("disable")
    assert found(catalog, "compared") == [
        compares("collateral.0", "integrity", "setup.0 (systemd.action)")
    ]
    # A mask is one link, of the masked unit's own name; stopping a unit writes nothing.
    for action in ("mask", "stop"):
        disabled(action)
        assert found(catalog, "compared") == []


def test_the_views_say_which_files_a_step_changes_or_compares() -> None:
    write = {"node": "web", "path": "/srv/x", "content": ""}
    assert LIBRARY.primitives["file.write"].files(write) == ("/srv/x",)
    assert LIBRARY.primitives["file.write"].files({"node": "web"}) == ()
    given: Mapping[str, JsonValue] = {"node": "web", "paths": ["/srv/a", "/srv/b"]}
    assert LIBRARY.probes["integrity"].files(given) == ("/srv/a", "/srv/b")
    assert LIBRARY.probes["file_unchanged"].files({"node": "web", "path": "/srv"}) == ("/srv",)
    assert LIBRARY.probes["unit_state"].files(NGINX_RUNS) == ()


def test_a_view_that_says_nothing_of_endpoints_finds_nothing(catalog: Path) -> None:
    add(catalog, TRUTH, "collateral", probe("http_get", node="web", endpoint="gone"))
    plain = StepView(lambda _: (), None)
    assert found(catalog, "endpoints", Library({}, {"http_get": plain})) == []
