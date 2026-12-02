"""Request guard against cross-site requests and DNS rebinding."""

import logging
from collections.abc import Set as AbstractSet
from urllib.parse import urlsplit

from flask import Flask, request

from .errors import ApiError

_log = logging.getLogger(__name__)

DEFAULT_ALLOWED_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

HOST_NOT_ALLOWED = "Host not allowed."
ORIGIN_NOT_ALLOWED = "Cross-origin request refused."


def parse_allowed_hosts(raw: str | None) -> frozenset[str]:
    """Builds the allowed-hostname set from ``LMAO_ALLOWED_HOSTS``.

    Args:
        raw (str | None): Comma-separated extra hostnames without ports.

    Returns:
        frozenset[str]: The default local hosts plus any non-empty entries.
    """
    extra = set()
    if raw:
        for entry in raw.split(","):
            host = entry.strip().lower()
            if host:
                if host.count(":") == 1:
                    _log.warning(
                        "LMAO_ALLOWED_HOSTS entry %r includes a port and will not match.",
                        host,
                    )
                extra.add(host)
    return DEFAULT_ALLOWED_HOSTS | frozenset(extra)


def _extract_hostname(host: str | None) -> str | None:
    if not host or any(ch.isspace() for ch in host):
        return None
    if "@" in host or "\\" in host or host.endswith(":"):
        return None
    try:
        parsed = urlsplit(f"//{host}")
        _ = parsed.port
    except ValueError:
        return None
    if parsed.path or parsed.query or parsed.fragment:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    hostname = parsed.hostname
    if not hostname or hostname.endswith("."):
        return None
    return hostname.lower()


def _extract_origin_netloc(origin: str) -> str | None:
    if not origin or origin == "null" or any(ch.isspace() for ch in origin):
        return None
    if "@" in origin or "\\" in origin:
        return None
    try:
        parsed = urlsplit(origin)
        _ = parsed.port
    except ValueError:
        return None
    if not parsed.scheme or not parsed.netloc or parsed.netloc.endswith(":"):
        return None
    if parsed.path or parsed.query or parsed.fragment:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    hostname = parsed.hostname
    if not hostname or hostname.endswith("."):
        return None
    return parsed.netloc.lower()


def check_request(
    host: str | None,
    origin: str | None,
    method: str,
    allowed_hosts: AbstractSet[str],
) -> str | None:
    """Checks Host on every request and Origin on unsafe methods.

    Args:
        host (str | None): The request's ``Host`` header.
        origin (str | None): The request's ``Origin`` header, if present.
        method (str): The HTTP method.
        allowed_hosts (AbstractSet[str]): Allowed hostnames (without ports).

    Returns:
        str | None: An error message if the request must be refused, else None.
    """
    hostname = _extract_hostname(host)
    if hostname is None or hostname not in allowed_hosts:
        return HOST_NOT_ALLOWED

    if method.upper() in _SAFE_METHODS or origin is None:
        return None

    origin_netloc = _extract_origin_netloc(origin)
    if origin_netloc is None or origin_netloc != host.lower():
        return ORIGIN_NOT_ALLOWED
    return None


def register_guard(app: Flask, allowed_hosts: AbstractSet[str]) -> None:
    """Rejects requests with a foreign Host or cross-origin unsafe method."""
    allowed = frozenset(entry.lower() for entry in allowed_hosts)

    @app.before_request
    def _guard_request() -> None:
        error = check_request(
            request.headers.get("Host"),
            request.headers.get("Origin"),
            request.method,
            allowed,
        )
        if error is not None:
            raise ApiError(error, status=403)
