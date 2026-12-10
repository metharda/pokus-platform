"""The executor's settings: every cap has a default and a bound, and nothing else is taken."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from potka_core.settings import SettingsError, check_model, load_settings
from potka_executor.settings import BODY_LIMIT, MIB, ExecutorSettings


def loaded(tmp_path: Path, said: dict[str, Any]) -> ExecutorSettings:
    path = tmp_path / "exec.json"
    path.write_text(json.dumps(said), encoding="utf-8")
    return load_settings(ExecutorSettings, path)


def test_a_service_without_a_file_runs_on_the_defaults() -> None:
    settings = load_settings(ExecutorSettings, None)
    assert settings.model_dump() == {
        "artifact_cap_bytes": 16 * 1024 * 1024,
        "count_limit_bytes": 1024 * 1024 * 1024,
        "max_calls_per_run": 10_000,
        "approval_grace_s": 10,
        "command_grace_s": 15,
        "orchestrator_timeout_s": 30,
        "validator_timeout_s": 30,
        "telemetry_timeout_s": 30,
        "command_threads": 32,
        "bundle_dir": None,
    }
    assert (MIB, BODY_LIMIT) == (1_048_576, 1_048_576)
    # Every value is of a settings type, at every depth.
    check_model(ExecutorSettings)


def test_the_bundle_is_the_releases_own_unless_another_is_set(tmp_path: Path) -> None:
    # A release holds its environment and its bundle side by side.
    assert ExecutorSettings().bundle() == Path(sys.prefix).parent / "policy"
    set_to = loaded(tmp_path, {"bundle_dir": "/srv/policy/served"})
    assert set_to.bundle() == Path("/srv/policy/served")


def test_a_file_sets_what_it_names_and_leaves_the_rest(tmp_path: Path) -> None:
    settings = loaded(tmp_path, {"max_calls_per_run": 50, "approval_grace_s": 1})
    assert (settings.max_calls_per_run, settings.approval_grace_s) == (50, 1)
    assert settings.artifact_cap_bytes == 16 * MIB


@pytest.mark.parametrize(
    "said",
    [
        {"artifact_cap_bytes": 0},
        {"artifact_cap_bytes": 1024 * MIB + 1},
        {"count_limit_bytes": 0},
        {"count_limit_bytes": 1024 * 1024 * MIB + 1},
        # Less would be counted than is kept.
        {"count_limit_bytes": 16 * MIB - 1},
        {"artifact_cap_bytes": 1024 * MIB, "count_limit_bytes": 1024 * MIB - 1},
        {"max_calls_per_run": 0},
        {"max_calls_per_run": 1_000_001},
        {"approval_grace_s": 0},
        {"approval_grace_s": 301},
        {"command_grace_s": 0},
        {"command_grace_s": 301},
        {"orchestrator_timeout_s": 0},
        {"orchestrator_timeout_s": 301},
        {"validator_timeout_s": 0},
        {"validator_timeout_s": 301},
        {"telemetry_timeout_s": 0},
        {"telemetry_timeout_s": 301},
        {"command_threads": 0},
        {"command_threads": 1025},
        {"bundle_dir": "policy"},
        {"bundle_dir": "../policy"},
        {"bundle_dir": ""},
        {"max_calls_per_run": "50"},
        {"max_calls_per_run": 50.0},
        {"max_calls_per_run": True},
        {"bundle_dir": 7},
        {"body_limit": 5},
        {"no_such_setting": 1},
    ],
)
def test_a_value_out_of_its_bounds_or_of_another_type_and_an_unknown_key_are_refused(
    tmp_path: Path, said: dict[str, Any]
) -> None:
    with pytest.raises(SettingsError):
        loaded(tmp_path, said)


@pytest.mark.parametrize(
    "said",
    [
        {"artifact_cap_bytes": 1},
        {"artifact_cap_bytes": 1024 * MIB, "count_limit_bytes": 1024 * MIB},
        {"count_limit_bytes": 1024 * 1024 * MIB},
        {"count_limit_bytes": 16 * MIB},
        {"max_calls_per_run": 1},
        {"max_calls_per_run": 1_000_000},
        {"approval_grace_s": 300},
        {"command_grace_s": 1},
        {"command_grace_s": 300},
        {"orchestrator_timeout_s": 1},
        {"orchestrator_timeout_s": 300},
        {"validator_timeout_s": 1},
        {"validator_timeout_s": 300},
        {"telemetry_timeout_s": 1},
        {"telemetry_timeout_s": 300},
        {"command_threads": 1},
        {"command_threads": 1024},
    ],
)
def test_a_value_at_its_bound_is_taken(tmp_path: Path, said: dict[str, Any]) -> None:
    settings = loaded(tmp_path, said)
    assert {key: getattr(settings, key) for key in said} == said


def test_the_settings_cannot_be_changed() -> None:
    settings = ExecutorSettings()
    with pytest.raises(ValueError, match="frozen"):
        settings.max_calls_per_run = 1
