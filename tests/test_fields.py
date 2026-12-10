"""
Unit tests for the checks of the fields of a provider: address, key and price.
"""

import pytest

from core.fields import (
    ERROR_TEXTS,
    InvalidField,
    clean_key,
    clean_price,
    normalize_url,
)

URL = "https://api.example.com/v1"


@pytest.mark.parametrize(
    "value, expected",
    [
        ("https://api.example.com/v1", URL),
        (" https://api.example.com/v1/ ", URL),
        ("http://localhost:1234/v1", "http://localhost:1234/v1"),
    ],
)
def test_normalize_url_accepts_http_urls(value, expected):
    assert normalize_url(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        None,
        5,
        "",
        "   ",
        "/",
        "https://",
        "api.example.com",
        "ftp://api.example.com",
        "https://user:pw@api.example.com/v1",
        "https://api.example.com/v1?key=1",
        "https://api.example.com/v1#frag",
        "https://api.example.com:notaport/v1",
        "https://[::1/v1",
        "https://" + "a" * 300,
    ],
)
def test_normalize_url_rejects_everything_else(value):
    with pytest.raises(InvalidField):
        normalize_url(value)


def test_an_error_carries_a_code_and_its_text():
    with pytest.raises(InvalidField) as error:
        normalize_url("ftp://api.example.com")

    assert error.value.code == "url_scheme"
    assert str(error.value) == ERROR_TEXTS["url_scheme"]


@pytest.mark.parametrize(
    "value",
    [
        "https://openrouter.ai/api/v1/responses",
        "https://openrouter.ai/api/v1/chat/completions/",
        "https://openrouter.ai/api/v1/models",
    ],
)
def test_normalize_url_drops_a_pasted_endpoint(value):
    assert normalize_url(value) == "https://openrouter.ai/api/v1"


@pytest.mark.parametrize("value", [None, "", "   "])
def test_no_key_is_an_empty_string(value):
    assert clean_key(value) == ""


def test_a_key_is_stripped():
    assert clean_key("  sk-secret-1234 ") == "sk-secret-1234"


@pytest.mark.parametrize(
    "key", [5, ["k"], "sk with space", "sk\nline", "sk-é", "x" * 501]
)
def test_an_unusable_key_is_refused(key):
    with pytest.raises(InvalidField):
        clean_key(key)


@pytest.mark.parametrize("value", [None, ""])
def test_no_price_is_none(value):
    assert clean_price(value) is None


def test_integer_and_zero_prices_become_floats():
    assert clean_price(0) == 0.0
    assert isinstance(clean_price(2), float)
    assert clean_price(0.4) == 0.4


@pytest.mark.parametrize(
    "bad", [-1, "5", True, [1], float("nan"), float("inf"), 10_001]
)
def test_an_unusable_price_is_refused(bad):
    with pytest.raises(InvalidField) as error:
        clean_price(bad)

    assert error.value.code == "price_invalid"
