"""The release's bundle: its files, its word and the executor's start must name one hash."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest
from potka_executor import release as release_module
from potka_executor.bundle import HASH_FILE, BundleError, bundle_hash, hash_file, kept_hash
from potka_executor.errors import Failure
from potka_executor.release import CHANGED, UNREADABLE, Release, agreed

PLATFORM = Path(__file__).resolve().parents[2]
FILES = {
    ".manifest": '{"roots": ["potka"]}\n',
    "potka/action.rego": "package potka.action\n",
    "tools/data.json": "{}\n",
}


def bundle(root: Path, files: dict[str, str] = FILES) -> Path:
    """A bundle in ROOT that states the hash its files have."""
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    stated = root / HASH_FILE
    stated.parent.mkdir(parents=True, exist_ok=True)
    stated.write_text(hash_file(bundle_hash(root)), encoding="utf-8")
    return root


def unavailable(release: Release) -> None:
    with pytest.raises(Failure) as raised:
        release.verify()
    assert raised.value.failure == "policy_unavailable"
    assert raised.value.__cause__ is None and raised.value.__context__ is None


def test_a_bundle_that_states_the_hash_its_files_have_is_agreed(tmp_path: Path) -> None:
    directory = bundle(tmp_path)
    assert agreed(directory) == bundle_hash(directory) == kept_hash(directory)
    release = Release(directory)
    assert (release.hash, release.fault) == (bundle_hash(directory), None)
    assert release.directory == directory
    # Asked again and again, it is the hash the executor started with.
    assert release.verify() == release.verify() == release.hash


def test_the_releases_own_bundle_is_agreed() -> None:
    release = Release(PLATFORM / "policy")
    assert release.fault is None
    assert release.verify() == kept_hash(PLATFORM / "policy")


@pytest.mark.parametrize(
    "change",
    [
        lambda root: (root / "potka/action.rego").write_text("package potka.other\n"),
        lambda root: (root / "tools/data.json").write_text('{"x": 1}\n'),
        lambda root: (root / "potka/more.rego").write_text("package potka.more\n"),
        lambda root: (root / ".manifest").unlink(),
        lambda root: (root / HASH_FILE).write_text(hash_file("0" * 64)),
    ],
    ids=["a-rule", "the-data", "a-new-file", "a-file-gone", "the-stated-hash"],
)
def test_files_that_have_another_hash_than_the_stated_one_are_no_bundle_to_start_on(
    tmp_path: Path, change: object
) -> None:
    directory = bundle(tmp_path)
    change(directory)  # type: ignore[operator]
    assert agreed(directory) is None
    release = Release(directory)
    assert (release.hash, release.fault) == (None, CHANGED)
    unavailable(release)


@pytest.mark.parametrize(
    "change",
    [
        lambda root: shutil.rmtree(root),
        lambda root: (root / HASH_FILE).unlink(),
        lambda root: (root / HASH_FILE).write_text("{"),
        lambda root: (root / HASH_FILE).write_text('{"hash": "abc"}'),
        lambda root: (root / "potka/link.rego").symlink_to(root / "potka/action.rego"),
    ],
    ids=["no-directory", "no-hash-file", "no-json", "no-sha256", "a-link"],
)
def test_a_directory_that_cannot_be_read_as_a_bundle_is_none_to_start_on(
    tmp_path: Path, change: object
) -> None:
    directory = bundle(tmp_path / "policy")
    change(directory)  # type: ignore[operator]
    with pytest.raises(BundleError):
        agreed(directory)
    release = Release(directory)
    assert (release.hash, release.fault) == (None, UNREADABLE)
    unavailable(release)


def test_an_executor_that_started_without_a_bundle_stays_without_one(tmp_path: Path) -> None:
    directory = bundle(tmp_path)
    (directory / "potka/action.rego").write_text("package potka.other\n", encoding="utf-8")
    release = Release(directory)
    assert release.fault == CHANGED
    # The directory is put right afterwards: the executor has no hash to hold it to.
    bundle(directory)
    assert agreed(directory) is not None
    unavailable(release)


def test_a_bundle_that_changes_after_the_start_stops_the_next_registration(
    tmp_path: Path,
) -> None:
    directory = bundle(tmp_path)
    release = Release(directory)
    started = release.verify()
    # Its files change and its hash file is left: it still states the hash of the start.
    (directory / "potka/action.rego").write_text("package potka.other\n", encoding="utf-8")
    assert kept_hash(directory) == started
    unavailable(release)
    # Another whole bundle, as after a deployment: it agrees with itself, not with the start.
    bundle(directory, {**FILES, "potka/action.rego": "package potka.next\n"})
    assert agreed(directory) not in (None, started)
    unavailable(release)
    # The directory goes.
    shutil.rmtree(directory)
    unavailable(release)
    # The bundle of the start is back, file for file: runs start again.
    bundle(directory)
    assert release.verify() == started


def test_each_question_reads_the_files_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = bundle(tmp_path)
    read: list[Path] = []
    real = release_module.agreed

    def counted(path: Path) -> str | None:
        read.append(path)
        return real(path)

    monkeypatch.setattr(release_module, "agreed", counted)
    release = Release(directory)
    assert read == [directory]
    release.verify()
    release.verify()
    assert read == [directory] * 3


def test_the_hash_of_the_start_is_what_a_decision_must_carry(tmp_path: Path) -> None:
    directory = bundle(tmp_path)
    release = Release(directory)
    started = release.hash
    bundle(directory, {**FILES, "tools/data.json": '{"y": 2}\n'})
    # What the directory holds now is never what is returned.
    assert release.hash == started != agreed(directory)


def test_a_directory_the_system_refuses_is_none_to_start_on(tmp_path: Path) -> None:
    # A name longer than the system takes: an error of the system's own, no refusal of the
    # bundle's reader.
    directory = tmp_path / ("a" * 300)
    with pytest.raises(OSError, match="too long"):
        agreed(directory)
    release = Release(directory)
    assert (release.hash, release.fault) == (None, UNREADABLE)
    unavailable(release)


def test_a_file_whose_name_is_no_text_is_none_to_start_on(tmp_path: Path) -> None:
    directory = bundle(tmp_path)
    started = Release(directory)
    with open(os.fsencode(directory / "potka") + b"/\xff.rego", "wb"):
        pass
    with pytest.raises(ValueError, match="non-UTF-8") as raised:
        agreed(directory)
    assert not isinstance(raised.value, BundleError)
    assert (Release(directory).hash, Release(directory).fault) == (None, UNREADABLE)
    # And for an executor that started before the file was there, no run starts.
    unavailable(started)


@pytest.mark.parametrize("error", [PermissionError(13, "denied", "/srv/policy"), ValueError("x")])
def test_whatever_keeps_the_bundle_from_being_read_stops_a_run_and_is_not_passed_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    release = Release(bundle(tmp_path))

    def refuses(directory: Path) -> str:
        raise error

    monkeypatch.setattr(release_module, "bundle_hash", refuses)
    unavailable(release)
    started = Release(tmp_path)
    assert (started.hash, started.fault) == (None, UNREADABLE)
    unavailable(started)
