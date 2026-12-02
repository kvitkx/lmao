"""Unit tests for the Host and Origin request guard."""

import pytest

from api.guard import (
    DEFAULT_ALLOWED_HOSTS,
    HOST_NOT_ALLOWED,
    ORIGIN_NOT_ALLOWED,
    check_request,
    parse_allowed_hosts,
)


@pytest.mark.parametrize(
    "host",
    [
        "localhost",
        "LOCALHOST:5000",
        "127.0.0.1",
        "127.0.0.1:2866",
        "[::1]",
        "[::1]:5000",
    ],
)
def test_allowed_default_hosts(host):
    assert check_request(host, None, "GET", DEFAULT_ALLOWED_HOSTS) is None


@pytest.mark.parametrize(
    "host",
    [
        "evil.example",
        "localhost.evil.example",
        "evil.example:5000",
        "",
        None,
        "user@localhost",
        "localhost.",
        "localhost:",
        "localhost:abc",
        "localhost/path",
        "::1",  # unbracketed IPv6 in Host is malformed and fails urlsplit port parsing
    ],
)
def test_rejected_hosts(host):
    assert check_request(host, None, "GET", DEFAULT_ALLOWED_HOSTS) == HOST_NOT_ALLOWED


def test_allowed_hosts_env_extends_default_and_ignores_blanks():
    allowed = parse_allowed_hosts(" lmao.lan , ,  MY-VM  , ")

    assert check_request("lmao.lan", None, "GET", allowed) is None
    assert check_request("my-vm:2866", None, "GET", allowed) is None
    assert check_request("localhost:5000", None, "GET", allowed) is None
    assert (
        check_request("lmao.lan.evil.example", None, "GET", allowed) == HOST_NOT_ALLOWED
    )


def test_allowed_hosts_warns_on_entry_with_port(caplog):
    with caplog.at_level("WARNING"):
        parse_allowed_hosts("lmao.lan:2866")

    assert "lmao.lan:2866" in caplog.text


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE"])
def test_origin_absent_is_allowed_on_unsafe_methods(method):
    assert check_request("localhost:5000", None, method, DEFAULT_ALLOWED_HOSTS) is None


@pytest.mark.parametrize(
    "host, origin",
    [
        ("localhost:5000", "http://localhost:5000"),
        ("localhost:5000", "https://LOCALHOST:5000"),
        ("LOCALHOST:5000", "http://localhost:5000"),
        ("127.0.0.1:2866", "https://127.0.0.1:2866"),
        ("[::1]:5000", "http://[::1]:5000"),
        ("localhost", "https://localhost"),
    ],
)
def test_matching_origin_is_allowed_regardless_of_scheme(host, origin):
    assert check_request(host, origin, "POST", DEFAULT_ALLOWED_HOSTS) is None


@pytest.mark.parametrize(
    "origin",
    [
        "http://localhost:2866",
        "http://localhost",
        "http://evil.example:5000",
        "http://evil.example",
        "null",
        "not-a-url",
        "",
        "http://localhost:5000/extra",
        "http://user@localhost:5000",
    ],
)
def test_bad_or_mismatched_origin_is_rejected_on_unsafe_methods(origin):
    assert (
        check_request("localhost:5000", origin, "POST", DEFAULT_ALLOWED_HOSTS)
        == ORIGIN_NOT_ALLOWED
    )


@pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS"])
def test_safe_methods_ignore_foreign_origin(method):
    assert (
        check_request(
            "localhost:5000", "http://evil.example", method, DEFAULT_ALLOWED_HOSTS
        )
        is None
    )


def test_host_check_runs_before_origin_check():
    assert (
        check_request(
            "evil.example:5000",
            "http://evil.example:5000",
            "POST",
            DEFAULT_ALLOWED_HOSTS,
        )
        == HOST_NOT_ALLOWED
    )
