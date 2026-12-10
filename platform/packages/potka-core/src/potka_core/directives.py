"""The directives of nginx's configuration that no patch writes.

A file of nginx's configuration is changed by a patch, and a patch writes
only the directives that its path's list names. Some directives no list
may name: what they name is read as configuration, loaded as code, run, or
written to by a server that starts as root. One rule for everything that
keeps a patch off them: a blueprint description's lists, a run's context
and the check of a patch.

- ``include`` names a file that is read as configuration, where no list
  is held to.
- ``load_module`` and ``ssl_engine`` name code that is loaded. So can the
  key of a certificate (``*_certificate_key``, which takes an engine's
  name) and ``env`` (a variable that makes every program started load a
  library).
- A log's directives (every name that ends with ``_log``) name a file
  that is written, as do ``pid``, ``lock_file``, ``working_directory``,
  ``google_perftools_profiles`` and an upstream's ``state``. Every name
  that ends with ``_path`` or ``_store`` is refused with them: a place
  for temporary files, a cache, stored answers or a module's recordings.
  ``dav_methods`` lets a request write files, and
  ``client_body_in_file_only`` keeps what a request sent as one.
- The directives of the modules that run a program, a script or rules
  that can do either: Perl's (``perl``, ``perl_*``), JavaScript's
  (``js_*``), Lua's (``lua_*``, ``*_by_lua*``), Ruby's (``mruby_*``), the
  media module's ``exec`` and ``exec_*``, Passenger's (``passenger_*``)
  and ModSecurity's (``modsecurity``, ``modsecurity_*``).
  ``xslt_stylesheet`` names a stylesheet, which can write files.
  ``fastcgi_param``, ``scgi_param`` and ``uwsgi_param`` name the script or
  the module that another server runs.
- ``user`` names the account the workers run as: as root, everything any
  directive does is done as root.

The rule is by name and refuses more than it must (a switch like
``rewrite_log``, a cookie's ``proxy_cookie_path``): a name that looks
like one of these is not worth telling apart. The names are nginx's own
and those of modules packaged for it, as their documentation gives them.
A module that is not known here is kept off by the path's list, which
names what a patch may write and nothing else.
"""

from __future__ import annotations

import re
from typing import Final

NAME: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")
"""A directive's name as a list writes it: plain, with no quote and no backslash."""
NAMES: Final = frozenset(
    {
        "client_body_in_file_only",
        "dav_methods",
        "env",
        "fastcgi_param",
        "google_perftools_profiles",
        "include",
        "load_module",
        "lock_file",
        "pid",
        "scgi_param",
        "ssl_engine",
        "state",
        "user",
        "uwsgi_param",
        "working_directory",
        "xslt_stylesheet",
    }
)
"""The directives no list names, by their whole name."""
ENDINGS: Final = ("_log", "_path", "_store", "_certificate_key")
"""How the name of a directive ends that names what is written, or a key that an engine loads."""
MODULES: Final = ("exec", "js", "lua", "modsecurity", "mruby", "passenger", "perl")
"""The first part of the names of a module's directives that run a program or a script."""
BY_LUA: Final = "_by_lua"


def is_name(word: str) -> bool:
    """Whether WORD is a directive's name as a list writes it."""
    return NAME.fullmatch(word) is not None


def never(name: str) -> bool:
    """Whether no patch writes the directive NAME, whatever a path's list says.

    Args:
        name: A directive's name, as it is written in a file or in a list.
    """
    first = name.split("_", 1)[0]
    return name in NAMES or name.endswith(ENDINGS) or first in MODULES or BY_LUA in name
