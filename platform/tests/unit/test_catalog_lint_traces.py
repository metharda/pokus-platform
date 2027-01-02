"""The catalog lint's rule on what a step would write that tells of it: by the scan's own words."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from potka_cli.main import library_views
from potka_core.catalog.lint import MAX_COMBINATIONS, Library, lint
from potka_primitives.library import PRIMITIVES
from potka_primitives.traces import KINDS, words
from potka_testing.fixture_catalog import copy_fixture, edit_yaml
from potka_testing.tool_views import LIBRARY, TOOLS

ONE = "scenarios/FIXTURE-001/1/scenario.yaml"
CONTROL = "scenarios/FIXTURE-CONTROL-000/1/scenario.yaml"
NAME = "hold a name of the platform"
ID = "hold what has the form of a scenario's ID"
PRIMITIVE = "hold a fault primitive's name"
MANY = (
    f"have a text with more than {MAX_COMBINATIONS} combinations of parameter values:"
    " they cannot all be read"
)


@pytest.fixture
def catalog(tmp_path: Path) -> Path:
    return copy_fixture(tmp_path / "catalog")


def found(root: Path, library: Library = LIBRARY) -> list[tuple[str, str]]:
    findings = lint(root, TOOLS, library)
    return [(one.path, one.message) for one in findings if one.rule == "traces"]


def write(
    root: Path,
    content: Any,
    file: str = ONE,
    phase: str = "setup",
    parameters: dict[str, Any] | None = None,
    **params: Any,
) -> None:
    """One step in PHASE of the scenario FILE that writes CONTENT."""
    given = {"node": "web", "path": "/etc/fixture-app/a.conf", "content": content, **params}

    def change(data: Any) -> None:
        data[phase] = [{"primitive": "file.write", "params": given}]
        data["parameters"].update(parameters or {})

    edit_yaml(root, file, change)


def said(*problems: str, place: str = "setup.0", file: str = ONE) -> list[tuple[str, str]]:
    return [(file, f"{place}: file.write: its parameters {one}") for one in problems]


@pytest.mark.parametrize(
    ("content", "problems"),
    [
        ("worker_processes 2;\n", ()),
        ("# by PoKuS\n", (NAME,)),
        ("ssl_ciphers AES-128;\n", (ID,)),
        ("x NGX-001\n", (ID,)),
        ("TLS 1-123, AES-1280, ngx-001\n", ()),
        ("# disk.fill\n", (PRIMITIVE,)),
        ("POTKA-123 file.write", (PRIMITIVE, NAME, ID)),
        ({"level": ["a", {"AES-128": 1}]}, (ID,)),
        ({"level": ["a", {"b": "pg.stop"}]}, (PRIMITIVE,)),
        (["a$$b", 128, None, True], ()),
    ],
)
def test_a_word_in_a_step_s_parameters_is_a_finding_that_does_not_hold_it(
    catalog: Path, content: Any, problems: tuple[str, ...]
) -> None:
    write(catalog, content)
    assert found(catalog) == said(*problems)
    write(catalog, content, file=CONTROL)
    assert found(catalog)[len(problems) :] == said(*problems, file=CONTROL)


def test_every_step_that_changes_a_target_is_read_and_no_probe_is(catalog: Path) -> None:
    write(catalog, "AES-128", phase="inject")
    assert found(catalog) == said(ID, place="inject.0")
    write(catalog, "a", path="/etc/fixture-app/NGX-001")
    assert found(catalog) == [*said(ID, place="inject.0"), *said(ID)]

    def ask(data: Any) -> None:
        data.update(setup=[], inject=[])
        data["confirm"][1]["params"]["unit"] = "potka.service"

    edit_yaml(catalog, ONE, ask)
    assert found(catalog) == []


def test_a_word_that_comes_together_in_one_instance_is_found(catalog: Path) -> None:
    def bits(*values: Any) -> dict[str, Any]:
        return {"bits": {"type": "choice", "values": list(values)}}

    write(catalog, "AES-${bits}", parameters=bits(56, 1024, 4096))
    assert found(catalog) == []
    write(catalog, "AES-${bits}", parameters=bits(56, 1024, 128))
    assert found(catalog) == said(ID)
    write(catalog, "${bits}", parameters=bits("none", "AES-128"))
    assert found(catalog) == said(ID)
    # A range gives numbers; with a text before it each of them is read.
    span = {"bits": {"type": "range", "min": 1, "max": 100}}
    write(catalog, "AES-${bits}", parameters=span)
    assert found(catalog) == said(ID)


def test_a_text_with_too_many_instances_is_a_finding_and_a_number_is_no_text(
    catalog: Path,
) -> None:
    def span(most: int) -> dict[str, Any]:
        return {"n": {"type": "range", "min": 1, "max": most}}

    write(catalog, "a ${n}", parameters=span(MAX_COMBINATIONS))
    assert found(catalog) == []
    write(catalog, "a ${n}", parameters=span(MAX_COMBINATIONS + 1))
    assert found(catalog) == said(MANY)
    write(catalog, "${n}", parameters=span(MAX_COMBINATIONS + 1))
    assert found(catalog) == []


def test_a_step_the_library_has_not_is_read_too_and_a_library_without_words_reads_none(
    catalog: Path,
) -> None:
    write(catalog, "AES-128")
    assert found(catalog, Library({}, {}, library_views().tells)) == said(ID)
    assert found(catalog, Library({}, {})) == []


def test_the_lint_s_words_are_the_scan_s() -> None:
    tells = library_views().tells
    texts = ["potka", "A-000", *PRIMITIVES, "a", "\udcff POKUS"]
    for text in texts:
        kinds = {kind for kind, _ in words(text.encode(errors="replace"))}
        assert len(tells(text)) == len(kinds), text
    assert len(tells(" ".join(texts))) == len(KINDS) == 3
