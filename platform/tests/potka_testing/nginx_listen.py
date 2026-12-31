"""Addresses written in nginx's ``listen``, and what nginx made of each, for the tests.

`CASES` are the arguments of a ``listen``, as they could be written in a
file. ``tests/fixtures/nginx/listen.jsonl`` keeps what the real program
said of every one: its first line names the program and its package, and
each other line is one case, with the exit status of ``nginx -t`` and the
line in which nginx says what was wrong. Every path leads into a
directory that does not exist, so nginx makes no socket, and an address
it takes as one ends in its failure to bind it (`SOCKET`).

The kept file is written by this module with the program of the package
named, run as an ordinary user, and by nothing else::

    python -m potka_testing.nginx_listen /usr/sbin/nginx tests/fixtures/nginx/listen.jsonl \\
        "1.24.0-2ubuntu7.21 (Ubuntu 24.04)" 2026-12-16
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Final

KEPT: Final = Path(__file__).resolve().parents[1] / "fixtures" / "nginx" / "listen.jsonl"
SOCKET: Final = "nginx: [emerg] bind() to unix:"
"""How nginx's line begins when it took an address as a socket in the file system."""
X: Final = "/nonexistent/s"
CASES: Final[tuple[str, ...]] = (
    # A socket in the file system.
    f"unix:{X}",
    f"UNIX:{X}",
    f"UnIx:{X}",
    f'"unix:{X}"',
    f"'unix:{X}'",
    f"'Unix:{X}'",
    '"unix:/nonexistent/a b"',
    f"unix:{X}:80",
    "unix:nonexistent/s",
    "unix:@nonexistent/s",
    f"unix:{X} default_server",
    f"\n    unix:{X}",
    f"# a note\n    unix:{X}",
    "unix:\\/nonexistent/s",
    # None: a backslash, a quote inside, a variable, another place.
    f"\\unix:{X}",
    f"un\\ix:{X}",
    f"unix\\:{X}",
    f"\\tunix:{X}",
    f'\\"unix:{X}',
    f'"un\\"ix:{X}"',
    f'" unix:{X}"',
    f'u"nix:{X}',
    f"$u:{X}",
    f"${{u}}:{X}",
    "unix:",
    f"unix :{X}",
    f"http://unix:{X}",
    f"[unix:{X}]",
    f"127.0.0.1:8099 unix:{X}",
    f"127.0.0.1:8099 default_server unix:{X}",
    # Ordinary addresses.
    "127.0.0.1:8099",
    '"127.0.0.1:8099"',
)
CONFIGURATION: Final = """\
pid {at}/nginx.pid;
error_log {at}/error.log;
events {{}}
http {{
    access_log off;
    client_body_temp_path {at}/body;
    proxy_temp_path {at}/proxy;
    fastcgi_temp_path {at}/fastcgi;
    scgi_temp_path {at}/scgi;
    uwsgi_temp_path {at}/uwsgi;
    server {{
        listen {argument};
    }}
}}
"""
STAMP: Final = re.compile(r"^[0-9/]+ [0-9:]+ (\[[a-z]+\]) [0-9#]+: ")
"""The time and the process of a line of nginx's log, around its level."""


def kept() -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """The kept file: its first line, and its cases by what is written."""
    first, *rest = (json.loads(line) for line in KEPT.read_text(encoding="utf-8").splitlines())
    return first, {case["listen"]: case for case in rest}


def _ran(program: str, argument: str) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="potka-nginx-") as at:
        file = Path(at) / "nginx.conf"
        file.write_text(CONFIGURATION.format(at=at, argument=argument), encoding="utf-8")
        ended = subprocess.run(  # noqa: S603 (the program named, on the case's file)
            [program, "-t", "-p", at, "-c", str(file)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"},
            timeout=30,
            check=False,
        )
    said = ended.stderr.decode("utf-8", errors="replace").replace(at, "")
    lines = [STAMP.sub(r"nginx: \1 ", line) for line in said.splitlines()]
    wrong = [line for line in lines if "[emerg]" in line]
    return {"listen": argument, "status": ended.returncode, "said": wrong[0] if wrong else None}


def record(program: str, path: Path, package: str, day: str) -> None:
    """Have PROGRAM test every case and write what it said of each to PATH."""
    asked = [program, "-v"]
    version = subprocess.run(asked, capture_output=True, check=True, timeout=30)  # noqa: S603
    name = version.stderr.decode().strip()
    lines = [{"program": name, "package": package, "recorded": day}]
    lines += [_ran(program, argument) for argument in CASES]
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines)
    path.write_text(text, encoding="utf-8")


if __name__ == "__main__":
    record(sys.argv[1], Path(sys.argv[2]), sys.argv[3], sys.argv[4])
