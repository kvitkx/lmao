"""Where a base URL points, judged from its text alone.

Pure module: no DNS, no sockets, no I/O. Two questions, answered separately:

- exposure: does a call leave this machine in a way the user must confirm?
  `loopback` and `host` need no confirmation, `network` does.
- private: is the address on this machine or on a private network? That decides
  whether a server shares hardware with the models of a run (see `kinds`).

A name is judged by its spelling, never by what it resolves to: a name that
points to a private address is still `network` unless it is a known local name.
"""

import ipaddress
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from .connection import InvalidConnection, normalize_url

LOOPBACK = "loopback"
HOST = "host"
NETWORK = "network"

# Where a URL came from: typed by the user, or injected through the environment
# (by Compose, for example). Only the environment may name a Compose service.
SOURCE_USER = "user"
SOURCE_ENV = "env"

HOST_GATEWAY = "host.docker.internal"
THIS_HOST = "this_host"

_PRIVATE_SUFFIXES = (".local", ".lan", ".internal", ".home.arpa")
# The IPv6 address of the EC2 metadata service.
_METADATA_V6 = ipaddress.IPv6Address("fd00:ec2::254")
# A host a lenient resolver reads as an address: 127.1, 2130706433, 0x7f.0.0.1.
_NUMERIC_HOST_RE = re.compile(r"(?:0x[0-9a-f]+|[0-9]+)(?:\.(?:0x[0-9a-f]+|[0-9]+))*")


@dataclass(frozen=True)
class Location:
    """Where a base URL points.

    Attributes:
        url (str): The normalized URL.
        host (str): The lowercase host, without brackets or a trailing dot; an
            IPv4 address written inside an IPv6 one is the IPv4 address.
        exposure (str): `loopback`, `host` or `network`.
        private (bool): The address is on this machine or on a private network.
        group (str): What the server shares hardware with: `this_host` for
            `loopback` and `host`, otherwise the host.
    """

    url: str
    host: str
    exposure: str
    private: bool
    group: str


def _address(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """The IP address a host spells out, or None for a name."""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        return address.ipv4_mapped
    return address


def _exposure(host: str, address, source: str) -> str:
    if host == "localhost" or (address is not None and address.is_loopback):
        return LOOPBACK
    if host == HOST_GATEWAY:
        return HOST
    if source == SOURCE_ENV and address is None and "." not in host:
        return HOST
    return NETWORK


def _private(host: str, address) -> bool:
    if address is not None:
        return not address.is_global
    return "." not in host or host.endswith(_PRIVATE_SUFFIXES)


def locate(value: object, source: str = SOURCE_USER) -> Location:
    """Judges a base URL.

    Args:
        value (object): The URL as typed or read from the environment.
        source (str, optional): `SOURCE_USER` or `SOURCE_ENV`.

    Returns:
        Location: The normalized URL, its host and what follows from it.

    Raises:
        InvalidConnection: If the URL is not acceptable (see `normalize_url`),
            names an unspecified, link-local or metadata address, or has a
            numeric host that a resolver would read differently from a person.
    """
    url = normalize_url(value)
    host = (urlsplit(url).hostname or "").removesuffix(".")
    if not host:
        raise InvalidConnection("url_invalid")

    address = _address(host)
    if address is None:
        if _NUMERIC_HOST_RE.fullmatch(host):
            raise InvalidConnection("url_numeric_host")
    else:
        if address.is_unspecified:
            raise InvalidConnection("url_unspecified")
        if address.is_link_local or address == _METADATA_V6:
            raise InvalidConnection("url_link_local")
        host = str(address)

    exposure = _exposure(host, address, source)
    return Location(
        url=url,
        host=host,
        exposure=exposure,
        private=_private(host, address),
        group=THIS_HOST if exposure != NETWORK else host,
    )
