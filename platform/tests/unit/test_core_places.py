"""The places whose files are run, and the names of systemd's units."""

from __future__ import annotations

import pytest
from potka_core import places
from potka_core.places import (
    holds_command_place,
    holds_systemd_directory,
    in_command_place,
    in_systemd_directory,
    is_unit_file,
)
from potka_primitives import files


def test_the_places_are_one_list_of_whole_names_for_everything_that_uses_it() -> None:
    assert list(places.COMMAND_PLACES) == [
        "/etc/cron.d", "/etc/cron.daily", "/etc/cron.hourly", "/etc/cron.monthly",
        "/etc/cron.weekly", "/etc/crontab", "/etc/init.d", "/etc/ld.so.preload",
        "/etc/logrotate.conf", "/etc/logrotate.d", "/etc/profile", "/etc/profile.d",
        "/etc/rc.local", "/etc/sudoers", "/etc/sudoers.d", "/etc/systemd", "/etc/udev",
        "/lib/systemd", "/run/systemd", "/usr/lib/systemd", "/var/spool/cron",
    ]  # fmt: skip
    # The faults that write a file ask the same list.
    assert vars(files)["COMMAND_PLACES"] is places.COMMAND_PLACES


@pytest.mark.parametrize("place", places.COMMAND_PLACES)
def test_a_place_and_everything_below_it_is_in_a_place(place: str) -> None:
    assert in_command_place(place)
    assert in_command_place(f"{place}/a") and in_command_place(f"{place}/a/b.conf")
    # A name that only begins like a place is another file.
    for other in (f"{place}x", f"{place}.old", f"{place}-x/a", place[:-1]):
        assert not in_command_place(other), other
    assert not holds_command_place(place)
    assert not holds_command_place(f"{place}/a")


@pytest.mark.parametrize(
    "path",
    [
        "/etc/cron.deny",
        "/etc/crontab.old",
        "/etc/profiles",
        "/etc/systemd-x/a",
        "/etc/nginx",
        "/srv/etc/cron.d/a",
        "/var/spool/cronx",
        "/usr/lib/systemd2/a",
        "/opt/app/conf",
    ],
)
def test_a_path_elsewhere_is_in_no_place_and_holds_none(path: str) -> None:
    assert not in_command_place(path)
    assert not holds_command_place(path)


@pytest.mark.parametrize(
    "above", ["/etc", "/lib", "/run", "/usr", "/usr/lib", "/var", "/var/spool"]
)
def test_a_directory_above_a_place_holds_it(above: str) -> None:
    assert holds_command_place(above)
    assert not in_command_place(above)


def test_every_directory_above_a_place_holds_it_and_no_other_does() -> None:
    above = set()
    for place in places.COMMAND_PLACES:
        parts = place.split("/")
        above |= {"/".join(parts[:count]) for count in range(2, len(parts))}
    assert above == {"/etc", "/lib", "/run", "/usr", "/usr/lib", "/var", "/var/spool"}
    for path in above:
        assert holds_command_place(path), path
        # A name that only begins like such a directory holds nothing.
        assert not holds_command_place(path + "x") and not holds_command_place(path[:-1]), path


def test_the_kinds_of_units() -> None:
    assert places.UNIT_KINDS == (
        "automount", "device", "mount", "path", "scope", "service", "slice", "socket", "swap",
        "target", "timer",
    )  # fmt: skip


@pytest.mark.parametrize("kind", places.UNIT_KINDS)
def test_a_unit_s_file_and_a_file_of_its_additions_are_told_by_name(kind: str) -> None:
    assert is_unit_file(f"/srv/app/job.{kind}")
    assert is_unit_file(f"/job.{kind}")
    assert is_unit_file(f"/srv/units/job@a.{kind}.d/extra.conf")
    assert is_unit_file(f"/srv/units/job.{kind}.d")
    assert is_unit_file(f"/srv/job.{kind}/inside")
    assert is_unit_file(f"/srv/units/{kind}.d/extra.conf")
    assert is_unit_file(f"/srv/units/{kind}.d")
    # The kind is the name's whole end, after a dot.
    for path in (
        f"/srv/app/job.{kind}s",
        f"/srv/app/job.{kind}.conf",
        f"/srv/app/job{kind}",
        f"/srv/app/{kind}",
        f"/srv/app/job.{kind}.dir/a",
        f"/srv/app/job.{kind}.d2",
        f"/srv/app/job.{kind.upper()}",
    ):
        assert not is_unit_file(path), path


@pytest.mark.parametrize(
    "path", ["/etc/nginx/nginx.conf", "/etc/app/settings.d/a.conf", "/srv/app.d/x", "/srv/services"]
)
def test_another_file_is_no_unit(path: str) -> None:
    assert not is_unit_file(path)


@pytest.mark.parametrize(
    "path",
    [
        "/usr/local/lib/systemd/system",
        "/usr/local/lib/systemd",
        "/etc/xdg/systemd/user",
        "/home/app/.config/systemd/user",
        "/home/app/.config/systemd/user/job.conf",
        "/systemd",
    ],
)
def test_a_directory_of_systemd_s_and_everything_below_it_is_systemd_s(path: str) -> None:
    assert in_systemd_directory(path)


@pytest.mark.parametrize(
    "path", ["/srv/systemd-notes", "/srv/mysystemd/a", "/srv/systemd.txt", "/srv/SystemD/a"]
)
def test_a_name_that_only_holds_systemd_is_not_systemd_s(path: str) -> None:
    assert not in_systemd_directory(path)


@pytest.mark.parametrize(
    "path",
    [
        "/usr/local/lib",
        "/usr/local/share",
        "/usr/share",
        "/usr/local",
        "/etc/xdg",
        "/etc",
        "/home",
        "/home/app",
        "/home/app/.config",
        "/home/app/.local",
        "/home/app/.local/share",
        "/root",
        "/root/.config",
        "/root/.local/share",
        "/run/user",
        "/run/user/1000",
    ],
)
def test_a_directory_above_a_directory_of_systemd_s_holds_one(path: str) -> None:
    assert holds_systemd_directory(path)
    assert not in_systemd_directory(path)


@pytest.mark.parametrize(
    "path",
    [
        "/srv/app",
        "/etc/nginx",
        "/usr/local/bin",
        "/home/app/site",
        "/home/app/.configs",
        "/home/app/.local/state",
        "/home/app/.config/nginx",
        "/root/notes",
        "/rootx",
        "/run/user/1000/app",
        "/run/users",
        "/usr/local/lib/systemd",
        "/etc/xdg/systemd/user",
    ],
)
def test_another_directory_holds_none_of_systemd_s(path: str) -> None:
    assert not holds_systemd_directory(path)


def test_every_directory_above_one_of_systemd_s_holds_it() -> None:
    for place in places.SYSTEMD_DIRECTORIES:
        assert place.endswith("/systemd") and in_systemd_directory(place)
        parts = place.split("/")
        for depth in range(2, len(parts)):
            assert holds_systemd_directory("/".join(parts[:depth])), place
