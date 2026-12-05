"""
Unit tests for the address of a provider. A name is judged by its spelling.
"""

import socket

import pytest

from core.connection import ERROR_TEXTS, InvalidConnection
from core.locality import (
    HOST,
    LOOPBACK,
    NETWORK,
    SOURCE_ENV,
    SOURCE_USER,
    THIS_HOST,
    locate,
)


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:11434",
        "http://LOCALHOST",
        "http://localhost.:11434",
        "http://127.0.0.1:5000",
        "http://127.8.8.8",
        "http://[::1]:8080",
        "http://[::ffff:127.0.0.1]:8080",
    ],
)
def test_loopback_addresses_stay_on_this_machine(url):
    location = locate(url)

    assert location.exposure == LOOPBACK
    assert location.private is True
    assert location.group == THIS_HOST


def test_the_docker_host_gateway_is_this_host_without_confirmation():
    location = locate("http://host.docker.internal:11434")

    assert (location.exposure, location.private, location.group) == (
        HOST,
        True,
        THIS_HOST,
    )


def test_a_single_label_name_is_a_compose_service_only_from_the_environment():
    from_env = locate("http://ollama:11434", SOURCE_ENV)
    typed = locate("http://ollama:11434", SOURCE_USER)

    assert (from_env.exposure, from_env.group) == (HOST, THIS_HOST)
    assert (typed.exposure, typed.private, typed.group) == (NETWORK, True, "ollama")


@pytest.mark.parametrize(
    "url",
    [
        "https://api.example.com/v1",
        "http://ollama.lan:11434",
        "http://192.168.1.5:11434",
    ],
)
def test_the_environment_does_not_make_other_addresses_trusted(url):
    assert locate(url, SOURCE_ENV).exposure == NETWORK


@pytest.mark.parametrize(
    "url, private",
    [
        ("http://10.0.0.5:8000", True),
        ("http://172.20.1.1", True),
        ("http://192.168.1.5:11434", True),
        ("http://100.64.0.7", True),  # shared address space, for example Tailscale
        ("http://[fd00::1]:8000", True),
        ("http://gpu-box.lan", True),
        ("http://box.local:8000", True),
        ("http://box", True),
        ("https://api.openai.com/v1", False),
        ("http://8.8.8.8", False),
        ("http://[2606:4700::1111]", False),
        ("http://gpu.corp.example.com", False),
    ],
)
def test_private_addresses_are_told_from_public_ones(url, private):
    location = locate(url)

    assert location.exposure == NETWORK
    assert location.private is private


def test_servers_on_one_host_share_hardware_and_other_hosts_do_not():
    a = locate("http://192.168.1.5:11434")
    b = locate("http://192.168.1.5:8000/v1")
    c = locate("http://192.168.1.6:11434")

    assert a.group == b.group == "192.168.1.5"
    assert c.group != a.group
    assert locate("http://[::ffff:192.168.1.5]:1").group == "192.168.1.5"


def test_the_url_is_normalized():
    assert locate("http://localhost:1234/v1/chat/completions").url == (
        "http://localhost:1234/v1"
    )


@pytest.mark.parametrize(
    "url, code",
    [
        ("http://0.0.0.0:8080", "url_unspecified"),
        ("http://[::]:80", "url_unspecified"),
        ("http://127.1:8080", "url_numeric_host"),
        ("http://2130706433", "url_numeric_host"),
        ("http://0x7f.0.0.1", "url_numeric_host"),
        ("http://0177.0.0.1", "url_numeric_host"),
        ("http://169.254.169.254/latest", "url_link_local"),
        ("http://[::ffff:169.254.169.254]", "url_link_local"),
        ("http://[fe80::1]:80", "url_link_local"),
        ("http://[fd00:ec2::254]", "url_link_local"),
        ("http://./", "url_invalid"),
        ("ftp://localhost", "url_scheme"),
        ("http://user:pw@localhost", "url_parts"),
    ],
)
def test_an_address_that_cannot_be_judged_or_must_not_be_called_is_refused(url, code):
    with pytest.raises(InvalidConnection) as error:
        locate(url)

    assert error.value.code == code
    assert str(error.value) == ERROR_TEXTS[code]


def test_judging_an_address_never_asks_the_network(monkeypatch):
    def no_dns(*args, **kwargs):
        raise AssertionError("an address must be judged without DNS")

    monkeypatch.setattr(socket, "getaddrinfo", no_dns)
    monkeypatch.setattr(socket, "gethostbyname", no_dns)

    assert locate("http://api.example.com").exposure == NETWORK
