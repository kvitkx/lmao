"""One-time move of the saved connection and the saved Ollama URL into the
provider registry.

Idempotent: a second run finds nothing to do. Delete this module once nobody
upgrades from a version that saved them in connection.json and settings.json.
"""

import os

from .connection import ConnectionStore
from .registry import InvalidProvider, Registry
from .server_settings import SettingsStore

OPENAI_ID = "openai"
LOCAL_ID = "local"


def _connection(registry: Registry, store: ConnectionStore) -> list[str]:
    saved = store.load()
    if saved is None:
        return []
    # A key of the environment replaces the one of the file.
    key = None if registry.key_source(OPENAI_ID) == "env" else saved["api_key"]
    try:
        registry.add(
            OPENAI_ID,
            "openai_compat",
            saved["base_url"],
            key=key,
            price_in=saved["price_in"],
            price_out=saved["price_out"],
        )
    except InvalidProvider as e:
        # Already moved by an earlier run that stopped before the rename.
        if e.code != "id_taken":
            return [f"The saved connection was not moved: {e}"]
    os.replace(store.path, f"{store.path}.migrated")
    return []


def _ollama_url(registry: Registry, settings: SettingsStore) -> list[str]:
    saved = settings.load()
    url = saved["ollama_base_url"]
    if url is None:
        return []
    notes: list[str] = []
    local = next((r for r in registry.records() if r.id == LOCAL_ID), None)
    if local is not None and local.locked:
        notes.append("The saved Ollama URL was dropped: OLLAMA_BASE_URL is set.")
    elif local is None:
        try:
            registry.add(LOCAL_ID, "ollama", url)
        except InvalidProvider as e:
            return [f"The saved Ollama URL was not moved: {e}"]
    settings.save(None, saved["timeout_s"], saved["workers"])
    return notes


def migrate(
    registry: Registry, settings: SettingsStore, connection: ConnectionStore
) -> list[str]:
    """Moves the old saved values into the registry.

    The connection becomes the provider `openai` (not confirmed), with its key
    and prices; connection.json is renamed to connection.json.migrated. The saved
    Ollama URL becomes the provider `local`, unless OLLAMA_BASE_URL is set, and
    leaves settings.json. A value that cannot be moved stays where it is.

    Returns:
        list[str]: What the user should know; empty when everything was moved.
    """
    return [*_connection(registry, connection), *_ollama_url(registry, settings)]
