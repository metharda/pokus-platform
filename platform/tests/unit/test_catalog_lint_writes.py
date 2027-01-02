"""The catalog lint's rules on what a patch may write and where a fault may write."""

from __future__ import annotations

import copy
import shutil
from pathlib import Path
from typing import Any

import pytest
from potka_core import directives
from potka_core.catalog import lint as rules
from potka_core.catalog.lint import MAX_COMBINATIONS, WRITERS, Library, lint
from potka_testing import patchable
from potka_testing.fixture_catalog import copy_fixture, edit_yaml
from potka_testing.tool_views import LIBRARY, TOOLS

WEB = "blueprints/fixture-web.yaml"
STORE = "blueprints/fixture-store.yaml"
ONE = "scenarios/FIXTURE-001/1/scenario.yaml"
TWO = "scenarios/FIXTURE-002/1/scenario.yaml"
# The rule on a step's own parameters is left out: the library has no step.
NO_STEP = Library({}, {})
IN_A_PLACE = "it lies in a place whose files are run, or name commands that are run"
HOLDS_A_PLACE = "it holds a place whose files are run, or name commands that are run"
A_UNIT = "it is a unit of systemd, or a file of a unit's additions"
SYSTEMD_S = "it lies in a directory of systemd's, named systemd"
HOLDS_SYSTEMD_S = "it holds a directory of systemd's"
NO_TEXT = "it must give its node and its path, each as text"
NOT_NORMAL = "its path is no absolute path in its normal form"
# A writable directory of the fixture's database node.
SPARE = "/var/tmp"  # noqa: S108
# A unit's file in a readable directory of the web node.
UNIT = "/var/log/nginx/job.mount"
UNREAD = (
    ONE,
    "traces",
    "setup.0: file.write: its parameters have a text with more than 10000 combinations of"
    " parameter values: they cannot all be read",
)


@pytest.fixture
def catalog(tmp_path: Path) -> Path:
    return copy_fixture(tmp_path / "catalog")


def found(root: Path, library: Library = NO_STEP) -> list[tuple[str, str, str]]:
    return [(one.path, one.rule, one.message) for one in lint(root, TOOLS, library)]


def nowhere(node: str = "web") -> str:
    return f"its path is none of the fault write paths of the node {node}, nor below one"


def writes(
    root: Path,
    file: str = ONE,
    phase: str = "setup",
    primitive: str = "file.write",
    parameters: dict[str, Any] | None = None,
    **params: Any,
) -> None:
    """Add a step to PHASE of the scenario FILE, and PARAMETERS to the scenario's own."""

    def change(d: Any) -> None:
        d[phase].append({"primitive": primitive, "params": params})
        d["parameters"].update(parameters or {})

    edit_yaml(root, file, change)


def choice(*values: Any) -> dict[str, Any]:
    return {"type": "choice", "values": list(values)}


def span(low: int, high: int) -> dict[str, Any]:
    return {"type": "range", "min": low, "max": high}


def said(place: str, primitive: str, problem: str, file: str = ONE) -> tuple[str, str, str]:
    return (file, "written", f"{place}: {primitive}: {problem}")


# What a patch may write


def test_no_list_names_a_directive_that_no_patch_may_write(catalog: Path) -> None:
    refused = sorted(
        {*directives.NAMES, "error_log", "client_body_temp_path", "proxy_store", "js_set"}
        | {"ssl_certificate_key", "content_by_lua_block", "perl", "modsecurity_rules"}
    )
    listed = ["log_format", "includes", *refused, "paths", "proxy_set_header"]
    edit_yaml(catalog, WEB, lambda d: d["nodes"][0]["patchable_paths"][0].update(directives=listed))
    assert found(catalog) == [
        (
            WEB,
            "patchable",
            "the node web: the patchable path /etc/nginx: its directives name what no patch"
            f" may write: {', '.join(refused)}",
        )
    ]
    assert all(directives.never(name) for name in refused)
    # With the names that may be written and no other, nothing is found.
    edit_yaml(
        catalog,
        WEB,
        lambda d: d["nodes"][0]["patchable_paths"][0].update(
            directives=["log_format", "includes", "paths", "proxy_set_header"]
        ),
    )
    assert found(catalog) == []


def test_the_rule_asks_the_one_list_of_directives(
    catalog: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert vars(rules)["never"] is directives.never
    monkeypatch.setattr(rules, "never", lambda name: name == "listen")
    assert found(catalog) == [
        (
            WEB,
            "patchable",
            "the node web: the patchable path /etc/nginx: its directives name what no patch"
            " may write: listen",
        )
    ]


@pytest.mark.parametrize("form", ["plain", "nginx"])
@pytest.mark.parametrize(
    ("path", "problem"),
    [
        ("/etc/cron.d", IN_A_PLACE),
        ("/etc/cron.d/fixture", IN_A_PLACE),
        ("/etc/logrotate.d/fixture", IN_A_PLACE),
        ("/etc/sudoers", IN_A_PLACE),
        ("/etc/systemd/system.conf", IN_A_PLACE),
        ("/usr/lib/systemd/system", IN_A_PLACE),
        ("/var/spool/cron/crontabs/root", IN_A_PLACE),
        ("/usr", HOLDS_A_PLACE),
        ("/usr/lib", HOLDS_A_PLACE),
        ("/lib", HOLDS_A_PLACE),
        ("/run", HOLDS_A_PLACE),
        ("/var", HOLDS_A_PLACE),
        ("/var/spool", HOLDS_A_PLACE),
        ("/srv/fixture/job.service", A_UNIT),
        ("/srv/fixture/job.timer", A_UNIT),
        ("/srv/units/job.service.d/extra.conf", A_UNIT),
        ("/srv/units/job.socket.d", A_UNIT),
        ("/usr/local/lib/systemd/system/fixture.service", A_UNIT),
        # A unit in a place is said once, as a unit.
        ("/etc/systemd/system/fixture.service", A_UNIT),
        ("/srv/units/service.d/extra.conf", A_UNIT),
        ("/usr/local/lib/systemd/system", SYSTEMD_S),
        ("/usr/local/lib/systemd", SYSTEMD_S),
        ("/etc/xdg/systemd/user", SYSTEMD_S),
        ("/home/fixture/.config/systemd/user", SYSTEMD_S),
        ("/usr/local/lib", HOLDS_SYSTEMD_S),
        ("/etc/xdg", HOLDS_SYSTEMD_S),
        ("/home/fixture/.config", HOLDS_SYSTEMD_S),
        ("/home/fixture", HOLDS_SYSTEMD_S),
        ("/root", HOLDS_SYSTEMD_S),
        ("/usr/local", HOLDS_SYSTEMD_S),
    ],
)
def test_no_patchable_path_is_a_unit_or_in_or_above_a_place_whose_files_are_run(
    catalog: Path, path: str, problem: str, form: str
) -> None:
    def change(d: Any) -> None:
        d["nodes"][0]["allowed_read_paths"].append(path)
        entry = patchable.plain(path) if form == "plain" else patchable.nginx(path)
        d["nodes"][0]["patchable_paths"].append(entry)

    edit_yaml(catalog, STORE, change)
    assert found(catalog, LIBRARY) == [
        (STORE, "patchable", f"the node db: the patchable path {path}: {problem}")
    ]


@pytest.mark.parametrize("form", ["plain", "nginx"])
@pytest.mark.parametrize(
    "path",
    [
        "/srv/fixture/conf",
        "/etc/cron.deny",
        "/etc/crontab.old",
        "/etc/profiles",
        "/etc/systemd-x/a",
        "/srv/fixture/settings.d",
        "/srv/fixture/job.services",
        "/srv/etc/cron.d",
        "/opt",
    ],
)
def test_a_path_elsewhere_may_be_patched(catalog: Path, path: str, form: str) -> None:
    def change(d: Any) -> None:
        d["nodes"][0]["allowed_read_paths"].append(path)
        entry = patchable.plain(path) if form == "plain" else patchable.nginx(path)
        d["nodes"][0]["patchable_paths"].append(entry)

    edit_yaml(catalog, STORE, change)
    assert found(catalog, LIBRARY) == []


def test_every_patchable_path_of_every_node_is_checked_for_both(catalog: Path) -> None:
    def change(d: Any) -> None:
        first = d["nodes"][0]
        first["allowed_read_paths"].append("/etc/logrotate.d")
        first["patchable_paths"].append(
            patchable.nginx("/etc/logrotate.d", directives=["include", "listen"])
        )
        d["nodes"].append(copy.deepcopy(first) | {"alias": "db2"})

    edit_yaml(catalog, STORE, change)
    edit_yaml(
        catalog,
        WEB,
        lambda d: d["nodes"][0]["patchable_paths"].append(patchable.plain(UNIT)),
    )
    assert found(catalog, LIBRARY) == sorted(
        [
            (WEB, "patchable", f"the node web: the patchable path {UNIT}: {A_UNIT}"),
            *(
                (
                    STORE,
                    "patchable",
                    f"the node {alias}: the patchable path /etc/logrotate.d: {problem}",
                )
                for alias in ("db", "db2")
                for problem in (
                    IN_A_PLACE,
                    "its directives name what no patch may write: include",
                )
            ),
        ]
    )


# Where a fault may write


# The faults that act at a path a step names, written out: the tests below hold each.
AT_A_PATH = (
    "disk.fill",
    "disk.inode_exhaust",
    "file.mutate",
    "file.write",
    "nginx.corrupt_conf",
    "nginx.set_upstream",
    "permissions.break",
    "pg.break_hba",
    "pg.fill_disk",
)


def test_the_faults_that_act_at_a_path_a_step_names() -> None:
    assert sorted(WRITERS) == list(AT_A_PATH)


@pytest.mark.parametrize("primitive", AT_A_PATH)
@pytest.mark.parametrize("phase", ["setup", "inject"])
@pytest.mark.parametrize(
    "path",
    [
        "/srv/fixture-app/index.html",
        "/etc/fixture-app",
        "/etc/fixture-app/app.conf",
        "/etc/fixture-app/a/b/c.conf",
        "/etc/nginx/sites-available/default",
    ],
)
def test_a_step_may_write_a_declared_path_and_below_a_declared_directory(
    catalog: Path, path: str, phase: str, primitive: str
) -> None:
    writes(catalog, phase=phase, primitive=primitive, node="web", path=path)
    assert found(catalog) == []


@pytest.mark.parametrize("primitive", AT_A_PATH)
@pytest.mark.parametrize(("phase", "place"), [("setup", "setup.0"), ("inject", "inject.2")])
@pytest.mark.parametrize(
    "path",
    [
        "/etc/motd",
        "/srv/fixture-app",
        "/srv/fixture-app/index.html.old",
        "/srv/fixture-app/other.html",
        "/srv",
        "/etc/fixture-app2/app.conf",
        "/etc/fixture-ap",
        "/etc/fixture-app.conf",
        "/etc/nginx/sites-available.d/default",
        "/etc/nginx/nginx.conf",
        "/etc/nginx",
        "/etc",
        "/opt/zq-marked/file",
    ],
)
def test_a_step_writes_nowhere_else(
    catalog: Path, path: str, phase: str, place: str, primitive: str
) -> None:
    writes(catalog, phase=phase, primitive=primitive, node="web", path=path)
    assert found(catalog) == [said(place, primitive, nowhere())]
    # The finding names the node and never the path.
    assert "zq-marked" not in found(catalog)[0][2]


def test_a_node_s_paths_are_its_own(catalog: Path) -> None:
    writes(catalog, node="db", path="/etc/fixture-app/app.conf")
    assert found(catalog) == [
        said("setup.0", "file.write", "its node is no node of the blueprint fixture-web")
    ]
    # A node that declares no path is written nowhere: not by the scenario's own fill either.
    edit_yaml(catalog, STORE, lambda d: d["nodes"][0].update(fault_write_paths=[]))
    writes(catalog, TWO, node="db", path=f"{SPARE}/ledger.conf")
    writes(catalog, TWO, primitive="file.mutate", node="db", path="/etc/fixture-store/a.conf")
    assert found(catalog)[1:] == [
        said("inject.0", "disk.fill", nowhere("db"), TWO),
        said("setup.0", "file.write", nowhere("db"), TWO),
        said("setup.1", "file.mutate", nowhere("db"), TWO),
    ]
    edit_yaml(catalog, STORE, lambda d: d["nodes"][0].update(fault_write_paths=[SPARE]))
    assert found(catalog)[1:] == [said("setup.1", "file.mutate", nowhere("db"), TWO)]


@pytest.mark.parametrize(
    ("node", "path", "parameters"),
    [
        ("web", "/etc/fixture-app/${section}.conf", {}),
        ("web", "/etc/${place}/app.conf", {"place": choice("fixture-app", "fixture-app/b")}),
        ("web", "/etc/fixture-app/${number}.conf", {"number": span(1, 3)}),
        ("web", "/etc/fixture-app/${number}/${section}", {"number": span(-2, 2)}),
        ("${where}", "/etc/fixture-app/a.conf", {"where": choice("web")}),
        (
            "web",
            "${file}",
            {"file": choice("/etc/fixture-app/a", "/srv/fixture-app/index.html")},
        ),
        ("web", "/srv/fixture-app/index.html$$", {}),
    ],
)
def test_a_path_with_parameters_is_declared_in_every_instance(
    catalog: Path, node: str, path: str, parameters: dict[str, Any]
) -> None:
    edit_yaml(
        catalog,
        WEB,
        lambda d: d["nodes"][0]["fault_write_paths"].append("/srv/fixture-app/index.html$"),
    )
    writes(catalog, parameters=parameters, node=node, path=path)
    assert found(catalog) == []


@pytest.mark.parametrize(
    ("node", "path", "parameters", "problems"),
    [
        ("web", "/srv/${section}/index.html", {}, [nowhere()]),
        ("web", "/etc/${place}/a", {"place": choice("fixture-app", "other")}, [nowhere()]),
        ("web", "/etc/fixture-ap${end}/a", {"end": choice("p", "p2", "")}, [nowhere()]),
        ("web", "/etc/fixture-app${number}/a", {"number": span(1, 2)}, [nowhere()]),
        ("web", "${file}", {"file": choice("/etc/fixture-app/a", "/etc/motd")}, [nowhere()]),
        (
            "${where}",
            "/etc/fixture-app/a",
            {"where": choice("web", "db")},
            ["its node is no node of the blueprint fixture-web"],
        ),
        # A value that leads out of a declared directory makes a path that is refused as it
        # is written, and is never taken for one below the directory.
        ("web", "/etc/fixture-app/${name}", {"name": choice("a", "../cron.d/a")}, [NOT_NORMAL]),
        ("web", "/etc/fixture-app/${name}/a", {"name": choice("b", "")}, [NOT_NORMAL]),
        ("web", "/etc/fixture-app/${name}", {"name": choice("a", ".")}, [NOT_NORMAL]),
        (
            "web",
            "${file}",
            {"file": choice("/etc/fixture-app/a", "etc/fixture-app/a")},
            [NOT_NORMAL],
        ),
        ("web", "/etc/fixture-app/${name}", {"name": choice("a", "b\n")}, [NOT_NORMAL]),
        (
            "web",
            "${file}",
            {"file": choice("/etc/fixture-app/a", "/etc/motd", "/etc/fixture-app/..")},
            [NOT_NORMAL, nowhere()],
        ),
        (
            "web",
            "${number}",
            {"number": span(1, 2)},
            ["its node or its path is, in an instance, no text"],
        ),
        (
            "${flag}",
            "/etc/fixture-app/a",
            {"flag": choice("web", True)},
            ["its node or its path is, in an instance, no text"],
        ),
    ],
)
def test_a_path_that_is_not_declared_in_one_instance_is_found_once(
    catalog: Path, node: str, path: str, parameters: dict[str, Any], problems: list[str]
) -> None:
    writes(catalog, parameters=parameters, node=node, path=path)
    assert found(catalog) == [said("setup.0", "file.write", problem) for problem in problems]


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"node": "web"},
        {"path": "/etc/fixture-app/a"},
        {"node": "web", "path": 7},
        {"node": "web", "path": ["/etc/fixture-app/a"]},
        {"node": "web", "path": None},
        {"node": ["web"], "path": "/etc/fixture-app/a"},
        {"node": {"alias": "web"}, "path": "/etc/fixture-app/a"},
        {"node": 1, "path": "/etc/fixture-app/a"},
    ],
)
def test_a_step_that_names_no_node_or_no_path_as_text_is_a_finding(
    catalog: Path, params: dict[str, Any]
) -> None:
    writes(catalog, primitive="file.mutate", **params)
    assert found(catalog) == [said("setup.0", "file.mutate", NO_TEXT)]


def test_as_many_instances_as_can_be_checked_are_and_more_are_a_finding(catalog: Path) -> None:
    assert MAX_COMBINATIONS == 10_000
    most = {"first": span(1, 100), "second": span(1, 100)}
    writes(catalog, parameters=most, node="web", path="/etc/fixture-app/${first}/${second}")
    assert found(catalog) == []
    # One instance in ten thousand, the last, leads elsewhere, and it is found.
    edit_yaml(
        catalog,
        ONE,
        lambda d: d["setup"][0]["params"].update(path="/srv/work/${first}/${second}"),
    )
    declared = [
        *(f"/srv/work/{first}" for first in range(1, 100)),
        *(f"/srv/work/100/{second}" for second in range(1, 100)),
    ]
    edit_yaml(catalog, WEB, lambda d: d["nodes"][0]["fault_write_paths"].extend(declared))
    assert found(catalog) == [said("setup.0", "file.write", nowhere())]
    edit_yaml(catalog, ONE, lambda d: d["parameters"]["second"].update(max=101))
    assert found(catalog) == [
        UNREAD,
        said(
            "setup.0",
            "file.write",
            "its node and its path have more than 10000 combinations of parameter values:"
            " they cannot all be checked",
        ),
    ]


def test_only_the_parameters_of_the_node_and_the_path_make_instances(catalog: Path) -> None:
    many = {"first": span(1, 1000), "second": span(1, 1000)}
    writes(
        catalog,
        parameters=many,
        node="web",
        path="/etc/fixture-app/${section}.conf",
        content="${first} and ${second}",
    )
    # The content is another rule's to read.
    assert found(catalog) == [UNREAD]


@pytest.mark.parametrize(
    ("primitive", "params"),
    [
        # A unit's own files are where systemd keeps them, and no path a step names.
        ("systemd.break_unit", {"node": "web", "unit": "nginx.service", "exec_start": "/bin/x"}),
        ("systemd.action", {"node": "web", "unit": "nginx.service", "action": "mask"}),
        ("file.writes", {"node": "web", "path": "/etc/motd"}),
        ("disk.fills", {"node": "web", "path": f"{SPARE}/fill.part", "percent": 95}),
    ],
)
def test_another_primitive_s_path_is_not_this_rule_s(
    catalog: Path, primitive: str, params: dict[str, Any]
) -> None:
    writes(catalog, primitive=primitive, **params)
    assert [one for one in found(catalog) if one[1] == "written"] == []


def test_a_scenario_without_its_blueprint_has_that_finding_only(catalog: Path) -> None:
    writes(catalog, node="web", path="/etc/motd")
    edit_yaml(catalog, ONE, lambda d: d.update(blueprint="gone"))
    assert found(catalog) == [(ONE, "blueprint", "the blueprint gone is not in blueprints/")]


def test_every_version_of_a_scenario_is_checked(catalog: Path) -> None:
    shutil.copytree(catalog / "scenarios/FIXTURE-001/1", catalog / "scenarios/FIXTURE-001/2")
    second = "scenarios/FIXTURE-001/2/scenario.yaml"
    edit_yaml(catalog, second, lambda d: d.update(version=2))
    writes(catalog, second, node="web", path="/etc/motd")
    writes(catalog, node="web", path="/etc/fixture-app/a.conf")
    assert found(catalog) == [said("setup.0", "file.write", nowhere(), second)]


def test_with_the_library_a_step_s_own_parameters_are_found_beside_its_place(
    catalog: Path,
) -> None:
    writes(catalog, node="web", path="/etc/cron.d/fixture", content="x\n")
    assert [(rule, message.split(": ")[1]) for _, rule, message in found(catalog, LIBRARY)] == [
        ("params", "file.write"),
        ("written", "file.write"),
    ]
