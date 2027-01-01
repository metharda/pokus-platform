"""blueprints/<name>.yaml: the nodes of a system, their images, paths and endpoints."""

from __future__ import annotations

import json
from typing import Any

import pytest
from potka_core.catalog.blueprint import Blueprint, is_path, within
from potka_testing import patchable
from potka_testing.catalog_tree import blueprint_data
from pydantic import ValidationError


def load(data: dict[str, Any]) -> Blueprint:
    return Blueprint.model_validate_json(json.dumps(data))


def test_a_blueprint_loads() -> None:
    blueprint = load(blueprint_data())
    assert (blueprint.name, blueprint.version) == ("fixture-web", 3)
    assert (blueprint.probe_client.blueprint, blueprint.probe_client.version) == (
        "probe-client",
        "1.0.0",
    )
    web, cache = blueprint.nodes
    assert blueprint.node("web") is web
    assert blueprint.node("cache") is cache
    assert blueprint.node("db") is None
    assert (web.golden.blueprint, web.golden.version) == ("web-nginx-flask", "1.0.0")
    assert web.derived is not None
    assert (web.derived.name, web.derived.version) == ("fixture-web-jobs", 2)
    assert cache.derived is None
    assert web.services == ("nginx.service", "webapp.service")
    builder = web.component("report-builder")
    assert builder is not None
    assert builder.settings_file == "/etc/fixture/report-builder.conf"
    assert builder.settings == {"workers": 1, "batch_size": 50, "mode": "nightly"}
    assert web.component("other") is None
    assert web.allowed_read_paths == ("/etc/nginx", "/etc/fixture", "/var/log/nginx")
    site, settings = web.patchable_paths
    assert (site.path, site.format, site.validator) == (
        "/etc/nginx/nginx.conf",
        "nginx",
        ("nginx", "-t"),
    )
    assert site.directives == patchable.DIRECTIVES
    assert (site.validator_uid, site.validator_gid) == (33, 33)
    assert (settings.path, settings.format, settings.directives) == ("/etc/fixture", "plain", None)
    assert (settings.validator, settings.validator_uid, settings.validator_gid) == (
        None,
        None,
        None,
    )
    assert web.fault_write_paths == ("/srv", "/etc/nginx/nginx.conf")
    assert cache.fault_write_paths == ()
    assert (web.endpoints[0].scheme, web.endpoints[0].port, web.endpoints[0].path) == (
        "http",
        80,
        "/",
    )
    assert cache.endpoints[0].path is None
    assert blueprint.health[0].probe == "http_get"


@pytest.mark.parametrize(
    ("path", "roots", "inside"),
    [
        ("/etc/nginx", ("/etc/nginx",), True),
        ("/etc/nginx/nginx.conf", ("/etc/nginx",), True),
        ("/etc/nginx/sites/a.conf", ("/var", "/etc/nginx"), True),
        ("/etc/nginx-extra/a.conf", ("/etc/nginx",), False),
        ("/etc/nginx.conf", ("/etc/nginx",), False),
        ("/etc", ("/etc/nginx",), False),
        ("/etc/nginx", (), False),
    ],
)
def test_a_path_is_within_a_root_by_whole_parts(
    path: str, roots: tuple[str, ...], inside: bool
) -> None:
    assert within(path, roots) is inside


NGINX_OR_PLAIN = "an nginx path has its directives, and a plain path has none"
RUNNERS = "a validator has its user and its group, and a path without one has neither"


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda d: d["nodes"][1].update(alias="web"), "node alias given twice: web"),
        (
            lambda d: d["nodes"][0]["services"].append("nginx.service"),
            "service given twice: nginx.service",
        ),
        (
            lambda d: d["nodes"][0]["components"].append(dict(d["nodes"][0]["components"][0])),
            "component given twice: report-builder",
        ),
        (
            lambda d: d["nodes"][0]["endpoints"].append(dict(d["nodes"][0]["endpoints"][0])),
            "endpoint given twice: site",
        ),
        (
            lambda d: d["nodes"][0]["allowed_read_paths"].append("/etc/nginx"),
            "allowed read path given twice: /etc/nginx",
        ),
        (
            lambda d: d["nodes"][0]["patchable_paths"].append(
                patchable.plain("/etc/fixture", ["true"])
            ),
            "patchable path given twice: /etc/fixture",
        ),
        (
            lambda d: d["nodes"][0]["patchable_paths"].append(
                patchable.plain("/etc/nginx-extra/a.conf")
            ),
            "patchable but not readable: /etc/nginx-extra/a.conf",
        ),
        (
            lambda d: d["nodes"][0]["patchable_paths"].append(patchable.plain("/etc")),
            "patchable but not readable: /etc",
        ),
        (
            lambda d: d["nodes"][0]["patchable_paths"].append(
                patchable.plain("/etc/fixture/report-builder.conf", ["true"])
            ),
            "patchable paths inside each other: /etc/fixture/report-builder.conf in /etc/fixture",
        ),
        (
            lambda d: (
                d["nodes"][0]["allowed_read_paths"].append("/etc"),
                d["nodes"][0]["patchable_paths"].append(patchable.plain("/etc")),
            ),
            "inside each other: /etc/fixture in /etc, /etc/nginx/nginx.conf in /etc",
        ),
        (
            lambda d: d["nodes"][0]["fault_write_paths"].append("/srv"),
            "fault write path given twice: /srv",
        ),
        (
            lambda d: d["nodes"][0]["patchable_paths"][0]["directives"].append("listen"),
            "directive given twice: listen",
        ),
        (lambda d: d["nodes"][0]["patchable_paths"][0].update(directives=None), NGINX_OR_PLAIN),
        (lambda d: d["nodes"][0]["patchable_paths"][0].update(format="plain"), NGINX_OR_PLAIN),
        (lambda d: d["nodes"][0]["patchable_paths"][1].update(directives=[]), NGINX_OR_PLAIN),
        (
            lambda d: d["nodes"][0]["patchable_paths"][1].update(directives=["listen"]),
            NGINX_OR_PLAIN,
        ),
        (lambda d: d["nodes"][0]["patchable_paths"][1].update(format="nginx"), NGINX_OR_PLAIN),
        (lambda d: d["nodes"][0]["patchable_paths"][0].update(validator_uid=None), RUNNERS),
        (lambda d: d["nodes"][0]["patchable_paths"][0].update(validator_gid=None), RUNNERS),
        (lambda d: d["nodes"][0]["patchable_paths"][0].update(validator=None), RUNNERS),
        (lambda d: d["nodes"][0]["patchable_paths"][1].update(validator_uid=33), RUNNERS),
        (lambda d: d["nodes"][0]["patchable_paths"][1].update(validator_gid=33), RUNNERS),
        (lambda d: d["nodes"][0]["patchable_paths"][1].update(validator=["true"]), RUNNERS),
        (lambda d: d["nodes"][0].pop("derived"), "background components need a derived image"),
        (
            lambda d: d["nodes"][0].update(derived=None),
            "background components need a derived image",
        ),
        (
            lambda d: d["nodes"][0]["patchable_paths"].pop(1),
            "the settings file of report-builder is not patchable",
        ),
        (
            lambda d: d["nodes"][0]["components"][0].update(settings_file="/etc/fixture2/x.conf"),
            "the settings file of report-builder is not patchable",
        ),
        (
            lambda d: d["health"][0]["params"].update(port="${port}"),
            "a health probe uses a scenario parameter",
        ),
        (
            lambda d: d["nodes"][0]["endpoints"][0].update(path=None),
            "an http or https endpoint has a path, and a tcp endpoint has none",
        ),
        (
            lambda d: d["nodes"][1]["endpoints"][0].update(path="/"),
            "an http or https endpoint has a path, and a tcp endpoint has none",
        ),
        # Whether it keeps what it is sent is said of every HTTP endpoint and of no other.
        *(
            (change, "an http or https endpoint says whether it keeps nothing")
            for change in (
                lambda d: d["nodes"][0]["endpoints"][0].update(keeps_nothing=None),
                lambda d: d["nodes"][1]["endpoints"][0].update(keeps_nothing=True),
                lambda d: d["nodes"][1]["endpoints"][0].update(keeps_nothing=False),
            )
        ),
    ],
)
def test_a_blueprint_that_contradicts_itself_is_refused(change: Any, message: str) -> None:
    data = blueprint_data()
    change(data)
    with pytest.raises(ValidationError, match=message) as caught:
        load(data)
    assert caught.value.error_count() == 1


NOT_NORMAL = [
        "etc/nginx",
        "/",
        "",
        "/etc/nginx/",
        "//etc/nginx",
        "/etc//nginx",
        "/etc/./nginx",
        "/etc/../nginx",
        "/etc/nginx/..",
        "/etc/nginx/.",
        "/etc/ng\ninx",
        "/etc/ng\x00inx",
        "/etc/ng\x7finx",
        "/etc/ng\x85inx",
        "/etc/ng\u2028inx",
        "/etc/\u202enginx",
        "/etc/ng\u200binx",
        "/etc/ng\u00a0inx",
        "~/nginx",
]  # fmt: skip
NORMAL = ["/opt/app", "/e", "/etc/nginx.d/a b.conf", "/srv/…/x", "/a/..b"]


@pytest.mark.parametrize("path", NOT_NORMAL)
def test_a_path_that_is_not_absolute_and_normal_is_refused(path: str) -> None:
    assert not is_path(path)
    changes: tuple[Any, ...] = (
        lambda d: d["nodes"][0]["allowed_read_paths"].append(path),
        lambda d: d["nodes"][0]["patchable_paths"][0].update(path=path),
        lambda d: d["nodes"][0]["components"][0].update(settings_file=path),
        lambda d: d["nodes"][0]["fault_write_paths"].append(path),
    )
    for change in changes:
        data = blueprint_data()
        change(data)
        with pytest.raises(ValidationError) as caught:
            load(data)
        assert caught.value.error_count() == 1
        if ".." in path or "/." in path or not path.isprintable():
            assert "not an absolute path in its normal form" in str(caught.value)


@pytest.mark.parametrize("path", NORMAL)
def test_an_absolute_normal_path_is_accepted(path: str) -> None:
    assert is_path(path)
    data = blueprint_data()
    data["nodes"][0]["allowed_read_paths"].append(path)
    data["nodes"][0]["fault_write_paths"].append(path)
    node = load(data).nodes[0]
    assert path in node.allowed_read_paths and path in node.fault_write_paths


def test_readable_paths_may_lie_inside_each_other() -> None:
    data = blueprint_data()
    data["nodes"][0]["allowed_read_paths"] += ["/etc", "/etc/nginx/conf.d"]
    assert "/etc" in load(data).nodes[0].allowed_read_paths


def test_fault_write_paths_may_lie_inside_each_other_and_need_not_be_readable() -> None:
    data = blueprint_data()
    data["nodes"][0]["fault_write_paths"] = ["/srv", "/srv/app", "/opt/unread/file"]
    data["nodes"][1]["fault_write_paths"] = ["/var/lib/redis"]
    web, cache = load(data).nodes
    assert web.fault_write_paths == ("/srv", "/srv/app", "/opt/unread/file")
    assert cache.fault_write_paths == ("/var/lib/redis",)


def test_an_nginx_path_may_list_no_directive_and_a_plain_path_may_have_a_validator() -> None:
    data = blueprint_data()
    data["nodes"][0]["patchable_paths"] = [
        patchable.nginx("/etc/nginx/nginx.conf", None, []),
        patchable.plain("/etc/fixture", ["fixture-check", "--strict"]),
    ]
    data["nodes"][0]["patchable_paths"][1].update(validator_uid=1, validator_gid=2**31 - 1)
    site, settings = load(data).nodes[0].patchable_paths
    assert (site.directives, site.validator, site.validator_uid) == ((), None, None)
    assert (settings.directives, settings.validator) == (None, ("fixture-check", "--strict"))
    assert (settings.validator_uid, settings.validator_gid) == (1, 2**31 - 1)


@pytest.mark.parametrize(
    "name", ["a", "a" * 64, "listen", "http2_max_field_size", "proxy_set_header", "x9_"]
)
def test_a_directive_s_name_is_small_letters_digits_and_underscores(name: str) -> None:
    data = blueprint_data()
    data["nodes"][0]["patchable_paths"][0]["directives"] = [name]
    assert load(data).nodes[0].patchable_paths[0].directives == (name,)


def test_an_https_endpoint_the_largest_numbers_and_a_literal_dollar_sign() -> None:
    data = blueprint_data()
    data["version"] = 2**53 - 1
    data["nodes"][0]["derived"]["version"] = 2**53 - 1
    data["nodes"][0]["endpoints"].append(
        {
            "name": "secure",
            "scheme": "https",
            "port": 65535,
            "path": "/health",
            "keeps_nothing": False,
        }
    )
    data["nodes"][0]["components"][0]["settings"].update(limit=2**53 - 1, ratio=-0.5, zero=0)
    data["health"][0]["params"]["body"] = "costs 5 $$"
    blueprint = load(data)
    assert blueprint.version == 2**53 - 1
    assert blueprint.nodes[0].endpoints[1].scheme == "https"
    assert blueprint.nodes[0].components[0].settings["limit"] == 2**53 - 1
    assert blueprint.health[0].render({}) == {
        "node": "web",
        "endpoint": "site",
        "status": 200,
        "body": "costs 5 $",
    }


NOT_A_DIRECTIVE = [
    "", "Listen", "LISTEN", "9listen", "_listen", "listen ", " listen", "listen\n", "li sten",
    '"listen"', "li\\sten", "listen;", "listen{", "$listen", "list-en", "lïsten", "a" * 65,
]  # fmt: skip


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d.update(name="Fixture"),
        lambda d: d.update(name="fixture_web"),
        lambda d: d.update(version=0),
        lambda d: d.update(version=2**53),
        lambda d: d["nodes"][0]["derived"].update(version=2**53),
        lambda d: d.update(version="3"),
        lambda d: d.update(nodes=[]),
        lambda d: d.update(extra=1),
        lambda d: d.update(health=None),
        lambda d: d.update(probe_client=None),
        lambda d: d.update(probe_client="probe-client/1.0.0"),
        lambda d: d.update(probe_client={"blueprint": "probe-client"}),
        lambda d: d.update(probe_client={"blueprint": "probe-client", "version": 1.0}),
        lambda d: d.update(probe_client={"blueprint": "", "version": "1.0.0"}),
        lambda d: d["probe_client"].update(alias="client"),
        lambda d: d["probe_client"].update(derived={"name": "probes", "version": 1}),
        lambda d: d["nodes"][0].update(probe_client=True),
        lambda d: d["nodes"][0].update(alias="Web"),
        lambda d: d["nodes"][0].update(alias="web-1"),
        lambda d: d["nodes"][0].update(alias="a" * 16),
        lambda d: d["nodes"][0].update(golden="web-nginx-flask/1.0.0"),
        lambda d: d["nodes"][0]["golden"].update(version=1.0),
        lambda d: d["nodes"][0]["golden"].update(version=""),
        lambda d: d["nodes"][0]["golden"].update(blueprint=""),
        lambda d: d["nodes"][0]["golden"].update(fingerprint="0" * 64),
        lambda d: d["nodes"][0]["golden"].pop("version"),
        lambda d: d["nodes"][0]["derived"].update(name="Jobs"),
        lambda d: d["nodes"][0]["derived"].update(name="jobs-"),
        lambda d: d["nodes"][0]["derived"].update(name="-jobs"),
        lambda d: d["nodes"][0]["derived"].update(name="potka/jobs"),
        lambda d: d["nodes"][0]["derived"].update(version="2"),
        lambda d: d["nodes"][0]["derived"].update(version=0),
        lambda d: d["nodes"][0]["derived"].update(overlay="x"),
        lambda d: d["nodes"][0]["derived"].update(fingerprint="0" * 64),
        lambda d: d["nodes"][0].update(services=["nginx"]),
        lambda d: d["nodes"][0].update(services=["Nginx.service"]),
        lambda d: d["nodes"][0].update(services=["nginx.timer"]),
        lambda d: d["nodes"][0]["components"][0].update(name="Report Builder"),
        lambda d: d["nodes"][0]["components"][0].update(settings={}),
        lambda d: d["nodes"][0]["components"][0].update(settings={"a b": 1}),
        lambda d: d["nodes"][0]["components"][0].update(settings={"workers": 2**53}),
        lambda d: d["nodes"][0]["components"][0].pop("settings_file"),
        lambda d: d["nodes"][0]["patchable_paths"][0].update(validator=[]),
        lambda d: d["nodes"][0]["patchable_paths"][0].update(validator="nginx -t"),
        lambda d: d["nodes"][0]["patchable_paths"][0].update(validator=["nginx", ""]),
        lambda d: d["nodes"][0]["patchable_paths"][0].update(validator=["nginx", 1]),
        lambda d: d["nodes"][0]["patchable_paths"][0].pop("validator"),
        lambda d: d["nodes"][0]["patchable_paths"].append("/etc/nginx/nginx.conf"),
        lambda d: d["nodes"][0]["patchable_paths"][0].update(format="apache"),
        lambda d: d["nodes"][0]["patchable_paths"][0].update(format="Nginx"),
        lambda d: d["nodes"][0]["patchable_paths"][0].update(format=None),
        lambda d: d["nodes"][0]["patchable_paths"][0].update(format=["nginx"]),
        # A format that is neither is refused for itself, where nothing else is wrong.
        lambda d: d["nodes"][0]["patchable_paths"][1].update(format="apache"),
        lambda d: d["nodes"][0]["patchable_paths"][1].update(format="Plain"),
        lambda d: d["nodes"][0]["patchable_paths"][1].update(format=""),
        lambda d: d["nodes"][0]["patchable_paths"][1].update(format=None),
        lambda d: d["nodes"][0]["patchable_paths"][0].update(directives="listen"),
        lambda d: d["nodes"][0]["patchable_paths"][0].update(directives=[1]),
        lambda d: d["nodes"][0]["patchable_paths"][0].update(directives=[None]),
        *(
            lambda d, name=name: d["nodes"][0]["patchable_paths"][0].update(directives=[name])
            for name in NOT_A_DIRECTIVE
        ),
        *(
            lambda d, key=key, value=value: d["nodes"][0]["patchable_paths"][0].update({key: value})
            for key in ("validator_uid", "validator_gid")
            for value in (0, -1, 2**31, "33", 33.0, True, [33])
        ),
        lambda d: d["nodes"][0].update(fault_write_paths=None),
        lambda d: d["nodes"][0].update(fault_write_paths="/srv"),
        lambda d: d["nodes"][0].update(fault_write_paths=[["/srv"]]),
        lambda d: d["nodes"][0]["endpoints"][0].update(scheme="udp"),
        lambda d: d["nodes"][0]["endpoints"][0].update(port=0),
        lambda d: d["nodes"][0]["endpoints"][0].update(port=65536),
        lambda d: d["nodes"][0]["endpoints"][0].update(port="80"),
        lambda d: d["nodes"][0]["endpoints"][0].update(path="status"),
        lambda d: d["nodes"][0]["endpoints"][0].update(path="/a b"),
        lambda d: d["nodes"][0]["endpoints"][0].update(host="web.example.com"),
        lambda d: d["nodes"][0]["endpoints"][0].pop("path"),
        lambda d: d["nodes"][0]["endpoints"][0].pop("keeps_nothing"),
        lambda d: d["nodes"][1]["endpoints"][0].pop("keeps_nothing"),
        lambda d: d["nodes"][0]["endpoints"][0].update(keeps_nothing="yes"),
        lambda d: d["nodes"][0]["endpoints"][0].update(keeps_nothing=1),
    ],
)
def test_a_malformed_blueprint_is_refused(change: Any) -> None:
    data = blueprint_data()
    change(data)
    with pytest.raises(ValidationError) as caught:
        load(data)
    assert caught.value.error_count() == 1


@pytest.mark.parametrize("key", sorted(blueprint_data()))
def test_every_key_of_a_blueprint_is_required(key: str) -> None:
    data = blueprint_data()
    del data[key]
    with pytest.raises(ValidationError) as caught:
        load(data)
    assert [(error["type"], error["loc"]) for error in caught.value.errors()] == [
        ("missing", (key,))
    ]


@pytest.mark.parametrize("key", sorted(set(blueprint_data()["nodes"][0]) - {"derived"}))
def test_every_key_of_a_node_but_derived_is_required(key: str) -> None:
    data = blueprint_data()
    del data["nodes"][0][key]
    with pytest.raises(ValidationError) as caught:
        load(data)
    assert [(error["type"], error["loc"]) for error in caught.value.errors()] == [
        (
            "missing",
            (
                "nodes",
                0,
                key,
            ),
        )
    ]


@pytest.mark.parametrize("entry", [0, 1])
@pytest.mark.parametrize("key", sorted(patchable.plain("/a")))
def test_every_key_of_a_patchable_path_is_required(key: str, entry: int) -> None:
    data = blueprint_data()
    del data["nodes"][0]["patchable_paths"][entry][key]
    with pytest.raises(ValidationError) as caught:
        load(data)
    assert [(error["type"], error["loc"]) for error in caught.value.errors()] == [
        ("missing", ("nodes", 0, "patchable_paths", entry, key))
    ]


@pytest.mark.parametrize(
    ("change", "errors"),
    [
        # A step is a probe or a primitive: the wrong one is a missing key and an unknown one.
        (lambda d: d["health"].append({"primitive": "file.write", "params": {}}), 2),
        # A setting's normal value is a string, an integer, a number or a boolean.
        (lambda d: d["nodes"][0]["components"][0].update(settings={"workers": [1]}), 4),
        (lambda d: d["nodes"][0]["components"][0].update(settings={"workers": None}), 4),
    ],
)
def test_a_value_no_alternative_accepts_is_refused_once_for_each(change: Any, errors: int) -> None:
    data = blueprint_data()
    change(data)
    with pytest.raises(ValidationError) as caught:
        load(data)
    assert caught.value.error_count() == errors
