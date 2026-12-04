"""Server-level settings, saved by the settings screen.

Three values: the base URL of the local Ollama, the call timeout and the number
of cloud workers. A value that is not saved is None: the environment (for the
URL) or the registry default (for the numbers) applies. Plain JSON in the data
directory; there is no secret in it.
"""

import os

from .connection import InvalidConnection, normalize_url
from .jsonfile import read_json, write_json
from .ollama_client import BASE_URL_ENV, DEFAULT_BASE_URL
from .settings import SCOPE_EXECUTION, get_setting

WORKERS_RANGE = get_setting(SCOPE_EXECUTION, "workers").bounds
TIMEOUT_RANGE = get_setting(SCOPE_EXECUTION, "timeout_s").bounds


class InvalidSettings(ValueError):
    """Raised when a value cannot be saved. The text is for the user."""


def _url(value) -> str | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        return normalize_url(value)
    except InvalidConnection as e:
        raise InvalidSettings(
            str(e).replace("'base_url'", "'ollama_base_url'")
        ) from None


def _number(value, name: str, low: int, high: int) -> int | None:
    if value is None or value == "":
        return None
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not low <= value <= high
    ):
        raise InvalidSettings(
            f"Field '{name}' must be an integer from {low} to {high}."
        )
    return value


def effective_ollama_url(saved: str | None) -> str:
    """The Ollama URL in use: the saved one, else the environment, else the default."""
    return saved or os.environ.get(BASE_URL_ENV) or DEFAULT_BASE_URL


class SettingsStore:
    """Reads and writes the saved settings.

    Attributes:
        path (str): The JSON file. Its directory is created on the first save.
    """

    def __init__(self, path: str):
        self.path = path

    def load(self) -> dict:
        """Returns ollama_base_url, timeout_s and workers; None where not saved.
        A damaged file or value counts as not saved."""
        data = read_json(self.path) or {}
        values = {"ollama_base_url": None, "timeout_s": None, "workers": None}
        url = data.get("ollama_base_url")
        if isinstance(url, str) and url:
            values["ollama_base_url"] = url
        for key, (low, high) in (
            ("timeout_s", TIMEOUT_RANGE),
            ("workers", WORKERS_RANGE),
        ):
            value = data.get(key)
            if (
                isinstance(value, int)
                and not isinstance(value, bool)
                and low <= value <= high
            ):
                values[key] = value
        return values

    def save(self, ollama_base_url=None, timeout_s=None, workers=None) -> dict:
        """Validates and saves the values; a missing one is cleared.

        Raises:
            InvalidSettings: If a value is not acceptable. Nothing is saved.
        """
        values = {
            "ollama_base_url": _url(ollama_base_url),
            "timeout_s": _number(timeout_s, "timeout_s", *TIMEOUT_RANGE),
            "workers": _number(workers, "workers", *WORKERS_RANGE),
        }
        saved = {key: value for key, value in values.items() if value is not None}
        if saved:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            write_json(self.path, saved)
        else:
            self.delete()
        return values

    def delete(self) -> None:
        """Forgets every saved value. Does nothing if there are none."""
        try:
            os.remove(self.path)
        except FileNotFoundError:
            pass
