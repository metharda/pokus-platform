"""The directives of nginx's configuration that no patch writes, whatever a list says."""

from __future__ import annotations

import pytest
from potka_core import directives
from potka_core.directives import is_name, never

WRITTEN = [
    "access_log", "error_log", "rewrite_log", "uwsgi_log", "a_log",
    "pid", "lock_file", "working_directory", "google_perftools_profiles", "state",
    "client_body_temp_path", "proxy_temp_path", "fastcgi_temp_path", "scgi_temp_path",
    "uwsgi_temp_path", "proxy_cache_path", "fastcgi_cache_path", "scgi_cache_path",
    "uwsgi_cache_path", "proxy_store", "fastcgi_store", "scgi_store", "uwsgi_store",
    "upload_store", "dav_methods", "client_body_in_file_only",
    "record_path", "hls_path", "dash_path", "temp_path", "proxy_cookie_path",
]  # fmt: skip
"""Names of directives that name a file or a place that is written, or look like one."""
RUN = [
    "include", "load_module", "ssl_engine", "env",
    "ssl_certificate_key", "proxy_ssl_certificate_key", "grpc_ssl_certificate_key",
    "uwsgi_ssl_certificate_key",
    "perl", "perl_set", "perl_modules", "perl_require",
    "js_import", "js_include", "js_path", "js_set", "js_content", "js_var",
    "lua_package_path", "lua_package_cpath", "lua_code_cache",
    "content_by_lua", "content_by_lua_block", "content_by_lua_file", "init_by_lua_block",
    "set_by_lua", "access_by_lua_file",
    "mruby_content_handler", "mruby_init_code",
    "exec", "exec_push", "exec_pull", "exec_static", "exec_publish",
    "passenger_root", "passenger_ruby",
    "modsecurity", "modsecurity_rules", "modsecurity_rules_file", "modsecurity_rules_remote",
    "xslt_stylesheet", "fastcgi_param", "scgi_param", "uwsgi_param", "user",
]  # fmt: skip
"""Names of directives that name what is read as configuration, loaded or run, or who runs it."""
MAY_BE_LISTED = [
    "listen", "server", "server_name", "location", "root", "index", "return", "rewrite",
    "proxy_pass", "proxy_set_header", "proxy_read_timeout", "proxy_store_access", "upstream",
    "fastcgi_pass", "fastcgi_params", "uwsgi_pass", "worker_processes", "worker_connections",
    "keepalive_timeout", "client_max_body_size", "try_files", "error_page", "types", "map",
    "log_format", "log_not_found", "logs", "catalog", "storey", "restore", "states", "pids",
    "execute", "executor", "jsx", "json", "luau", "perlish", "passengers", "dav_access",
    "included", "load_modules", "ssl_engines", "cache_path_x", "paths", "pathway", "xpath",
    "ssl_certificate", "ssl_certificate_keys", "certificate_key", "environment", "envs",
    "mrubyx", "modsecurity2", "xslt_types", "client_body_buffer_size",
    "fastcgi_split_path_info", "users", "user_agent", "userid", "auth_pam_service_name",
]  # fmt: skip
"""Names a list may hold: none of them is refused, however close to one that is."""


@pytest.mark.parametrize("name", [*WRITTEN, *RUN])
def test_a_directive_that_names_what_is_written_loaded_or_run_is_never_written(name: str) -> None:
    assert never(name)
    assert is_name(name)


@pytest.mark.parametrize("name", MAY_BE_LISTED)
def test_another_directive_may_be_on_a_list(name: str) -> None:
    assert not never(name)
    assert is_name(name)


def test_the_rule_is_these_names_endings_and_modules_and_no_others() -> None:
    assert sorted(directives.NAMES) == [
        "client_body_in_file_only", "dav_methods", "env", "fastcgi_param",
        "google_perftools_profiles", "include", "load_module", "lock_file", "pid", "scgi_param",
        "ssl_engine", "state", "user", "uwsgi_param", "working_directory", "xslt_stylesheet",
    ]  # fmt: skip
    assert directives.ENDINGS == ("_log", "_path", "_store", "_certificate_key")
    assert directives.MODULES == (
        "exec", "js", "lua", "modsecurity", "mruby", "passenger", "perl",
    )  # fmt: skip
    assert directives.BY_LUA == "_by_lua"
    # Each part of the rule refuses by itself: a name that only one of them knows.
    for name in ("include", "x_log", "x_path", "x_store", "x_certificate_key", "x_by_lua_y"):
        assert never(name), name
    for module in directives.MODULES:
        assert never(module) and never(module + "_x") and not never(module + "x"), module


@pytest.mark.parametrize(
    "word",
    [
        "", "Listen", "LISTEN", "9listen", "_listen", "listen ", " listen", "listen\n", "li sten",
        '"listen"', "'listen'", "li\\sten", "listen;", "listen{", "$listen", "list-en", "lïsten",
        "a" * 65,
    ],
)  # fmt: skip
def test_a_name_is_plain_small_letters_digits_and_underscores(word: str) -> None:
    assert not is_name(word)
    assert is_name("a") and is_name("a" * 64) and is_name("http2_max_field_size")
