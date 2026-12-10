"""One-time move of the old saved values into the provider registry.

The saved connection (connection.json) becomes the provider `openai`; the saved
Ollama URL (`ollama_base_url` in settings.json) becomes the provider `local`.
Both files are read as they are: the classes that wrote them are gone.

Idempotent: a second run finds nothing to do. Delete this module once nobody
upgrades from a version that saved them there.
"""

import os

from .jsonfile import read_json, write_json
from .registry import InvalidProvider, Registry

OPENAI_ID = "openai"
LOCAL_ID = "local"
CONNECTION_FILE = "connection.json"
SETTINGS_FILE = "settings.json"


def _text(value) -> bool:
    return isinstance(value, str) and bool(value)


def _connection(registry: Registry, path: str) -> list[str]:
    saved = read_json(path)
    if not isinstance(saved, dict):
        return []
    base_url, api_key = saved.get("base_url"), saved.get("api_key")
    if not (_text(base_url) and _text(api_key)):
        return []
    prices = [saved.get("price_in"), saved.get("price_out")]
    if not all(isinstance(p, (int, float)) and not isinstance(p, bool) for p in prices):
        prices = [None, None]
    # A key of the environment replaces the one of the file.
    key = None if registry.key_source(OPENAI_ID) == "env" else api_key
    try:
        registry.add(
            OPENAI_ID,
            "openai_compat",
            base_url,
            key=key,
            price_in=prices[0],
            price_out=prices[1],
        )
    except InvalidProvider as e:
        # Already moved by an earlier run that stopped before the rename.
        if e.code != "id_taken":
            return [f"The saved connection was not moved: {e}"]
    os.replace(path, f"{path}.migrated")
    return []


def _ollama_url(registry: Registry, path: str) -> list[str]:
    saved = read_json(path)
    if not isinstance(saved, dict) or not _text(saved.get("ollama_base_url")):
        return []
    notes: list[str] = []
    local = next((r for r in registry.records() if r.id == LOCAL_ID), None)
    if local is not None and local.locked:
        notes.append("The saved Ollama URL was dropped: OLLAMA_BASE_URL is set.")
    elif local is None:
        try:
            registry.add(LOCAL_ID, "ollama", saved["ollama_base_url"])
        except InvalidProvider as e:
            return [f"The saved Ollama URL was not moved: {e}"]
    del saved["ollama_base_url"]
    if saved:
        write_json(path, saved)
    else:
        os.remove(path)
    return notes


def migrate(registry: Registry, data_dir: str) -> list[str]:
    """Moves the old saved values into the registry.

    The connection becomes the provider `openai` (not confirmed), with its key
    and prices; connection.json is renamed to connection.json.migrated. The saved
    Ollama URL becomes the provider `local`, unless OLLAMA_BASE_URL is set, and
    leaves settings.json. A value that cannot be moved stays where it is.

    Returns:
        list[str]: What the user should know; empty when everything was moved.
    """
    return [
        *_connection(registry, os.path.join(data_dir, CONNECTION_FILE)),
        *_ollama_url(registry, os.path.join(data_dir, SETTINGS_FILE)),
    ]
