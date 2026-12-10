"""Checks of the fields of a provider: its address, its key and its prices.

Pure module: no I/O. A refusal carries a code, and an API response carries the
text of that code, never the text of an exception.
"""

import math
from urllib.parse import urlsplit

MAX_URL_LENGTH = 200
MAX_KEY_LENGTH = 500
MAX_PRICE = 10_000  # per million tokens
# The client adds these itself: a pasted endpoint is not a base URL.
_ENDPOINT_SUFFIXES = ("/chat/completions", "/responses", "/models")


ERROR_TEXTS = {
    "url_required": "Field 'base_url' must be a URL.",
    "url_too_long": "Field 'base_url' is too long.",
    "url_invalid": "Field 'base_url' is not a valid URL.",
    "url_scheme": "Field 'base_url' must start with http:// or https://.",
    "url_parts": "Field 'base_url' must not contain credentials, a query or a fragment.",
    "url_unspecified": "Field 'base_url' must name a real address, not 0.0.0.0 or ::.",
    "url_numeric_host": (
        "Field 'base_url' has an ambiguous numeric host: write it as a.b.c.d."
    ),
    "url_link_local": (
        "Field 'base_url' must not point to a link-local or cloud metadata address."
    ),
    "key_type": "Field 'api_key' must be a string.",
    "key_too_long": "Field 'api_key' is too long.",
    "key_characters": "Field 'api_key' contains characters that are not allowed.",
    "price_invalid": (
        f"Fields 'price_in' and 'price_out' must be numbers from 0 to {MAX_PRICE} "
        "per million tokens."
    ),
    "price_pair": "Set both 'price_in' and 'price_out', or neither.",
}


class InvalidField(ValueError):
    """Raised when a field of a provider cannot be saved.

    Attributes:
        code (str): A key of `ERROR_TEXTS`.
    """

    def __init__(self, code: str):
        super().__init__(ERROR_TEXTS[code])
        self.code = code


def normalize_url(value) -> str:
    """Checks a base URL and returns it without a trailing slash.

    Raises:
        InvalidField: If it is not an http(s) URL with a host, or it carries
            credentials, a query or a fragment.
    """
    if not isinstance(value, str) or not value.strip():
        raise InvalidField("url_required")

    url = value.strip().rstrip("/")
    for suffix in _ENDPOINT_SUFFIXES:
        if url.lower().endswith(suffix):
            url = url[: -len(suffix)].rstrip("/")
    if len(url) > MAX_URL_LENGTH:
        raise InvalidField("url_too_long")

    try:
        parts = urlsplit(url)
        _ = parts.port  # a bad port number raises ValueError here
    except ValueError:
        raise InvalidField("url_invalid") from None

    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise InvalidField("url_scheme")
    if "@" in parts.netloc or parts.query or parts.fragment:
        raise InvalidField("url_parts")
    return url


def clean_key(value) -> str:
    """Returns the key, or an empty string if none was given."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise InvalidField("key_type")

    key = value.strip()
    if len(key) > MAX_KEY_LENGTH:
        raise InvalidField("key_too_long")
    if key and not (key.isascii() and key.isprintable() and " " not in key):
        raise InvalidField("key_characters")
    return key


def clean_price(value) -> float | None:
    """Returns a price per million tokens, or None if none was given."""
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidField("price_invalid")
    if not math.isfinite(value) or not 0 <= value <= MAX_PRICE:
        raise InvalidField("price_invalid")
    return float(value)
