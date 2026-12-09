"""The places of a system whose files are run, or name commands that are run.

One list for everything that keeps a written file from becoming a command
without anything else being asked: the fault primitives that write a file,
and, for the paths a tool may patch, the catalog lint's rule, a run's
registration and the check of every patch's path. The list is of the
places that are known, and no proof: that a file elsewhere is read by
nothing that runs what it says is its author's to hold. The names of
systemd's units and directories below are not the faults': a fault writes
where its scenario's author declared, and is held to the list.

A unit file is told by its name wherever it lies, and so is a directory of
systemd's: systemd reads units from more directories than a list can hold,
and every one of them lies in a directory named ``systemd``. A directory
above one is told by the directories systemd's own documentation names:
the system's, and in every home and every user's runtime directory, the
user's.
"""

from __future__ import annotations

from typing import Final

# Where a file is run, or names commands that are run, by itself: systemd's
# units, cron's tables, what a login or a boot reads.
COMMAND_PLACES: Final = (
    "/etc/cron.d",
    "/etc/cron.daily",
    "/etc/cron.hourly",
    "/etc/cron.monthly",
    "/etc/cron.weekly",
    "/etc/crontab",
    "/etc/init.d",
    "/etc/ld.so.preload",
    "/etc/logrotate.conf",
    "/etc/logrotate.d",
    "/etc/profile",
    "/etc/profile.d",
    "/etc/rc.local",
    "/etc/sudoers",
    "/etc/sudoers.d",
    "/etc/systemd",
    "/etc/udev",
    "/lib/systemd",
    "/run/systemd",
    "/usr/lib/systemd",
    "/var/spool/cron",
)
# The kinds of systemd's units: a unit's file is named <name>.<kind>.
UNIT_KINDS: Final = (
    "automount",
    "device",
    "mount",
    "path",
    "scope",
    "service",
    "slice",
    "socket",
    "swap",
    "target",
    "timer",
)
_UNITS: Final = tuple(f".{kind}" for kind in UNIT_KINDS)
# A directory of a unit's additions: <name>.<kind>.d holds files read as the unit's own,
# and <kind>.d (in a directory of systemd's) those read as every such unit's own.
_ADDITIONS: Final = tuple(f".{kind}.d" for kind in UNIT_KINDS)
_EVERY_UNIT_S: Final = frozenset(f"{kind}.d" for kind in UNIT_KINDS)
# The directories of systemd's that hold units, the system's: each is named systemd.
SYSTEMD_DIRECTORIES: Final = (
    "/etc/systemd",
    "/etc/xdg/systemd",
    "/lib/systemd",
    "/run/systemd",
    "/usr/lib/systemd",
    "/usr/local/lib/systemd",
    "/usr/local/share/systemd",
    "/usr/share/systemd",
)
# Below a home, a user's units are in .config/systemd and .local/share/systemd: these
# directories of a home are above one, and so is the home.
_ABOVE_IN_A_HOME: Final = ("", "/.config", "/.local", "/.local/share")


def in_command_place(path: str) -> bool:
    """Whether PATH is a command place or lies below one.

    Args:
        path: An absolute path in its normal form.

    Returns:
        True when a place of `COMMAND_PLACES` is PATH or a directory above it.
    """
    return any(path == place or path.startswith(place + "/") for place in COMMAND_PLACES)


def holds_command_place(path: str) -> bool:
    """Whether a command place lies below PATH.

    Args:
        path: An absolute path in its normal form.

    Returns:
        True when PATH is a directory above a place of `COMMAND_PLACES`.
    """
    return any(place.startswith(path + "/") for place in COMMAND_PLACES)


def is_unit_file(path: str) -> bool:
    """Whether PATH names a unit of systemd, or a file of a unit's additions.

    Args:
        path: An absolute path in its normal form.

    Returns:
        True when a part of the path ends like a unit's file (``.service``
        and the other kinds), like the directory of a unit's additions
        (``.service.d``), or is the directory of the additions of every
        unit of a kind (``service.d``), so ``/srv/app/job.timer`` and
        ``/srv/units/job.service.d/extra.conf`` both are.
    """
    return any(
        part in _EVERY_UNIT_S or part.endswith((*_UNITS, *_ADDITIONS)) for part in path.split("/")
    )


def in_systemd_directory(path: str) -> bool:
    """Whether PATH is a directory named ``systemd`` or lies below one.

    Every directory systemd reads units from lies in one, wherever it
    lies (``/usr/local/lib/systemd/system``, ``~/.config/systemd/user``).

    Args:
        path: An absolute path in its normal form.

    Returns:
        True when a part of the path is ``systemd``.
    """
    return "systemd" in path.split("/")


def holds_systemd_directory(path: str) -> bool:
    """Whether a directory of systemd's that holds units lies below PATH.

    Args:
        path: An absolute path in its normal form, not ``/``.

    Returns:
        True when PATH is a directory above one of `SYSTEMD_DIRECTORIES`;
        is ``/home``, a home (``/root``, ``/home/<user>``) or its
        ``.config``, ``.local`` or ``.local/share``; or is ``/run/user`` or
        a user's runtime directory (``/run/user/<uid>``), which holds
        ``systemd``.
    """
    if any(place.startswith(path + "/") for place in SYSTEMD_DIRECTORIES):
        return True
    parts = path.split("/")
    if path in ("/home", "/run/user") or (parts[1:3] == ["run", "user"] and len(parts) == 4):
        return True
    if parts[1] == "root":
        home = "/root"
    elif parts[1] == "home" and len(parts) > 2:
        home = "/".join(parts[:3])
    else:
        return False
    return path[len(home) :] in _ABOVE_IN_A_HOME
