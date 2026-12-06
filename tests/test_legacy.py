"""
Unit tests for the one-time move of the old saved values into the registry.
"""

import os

import pytest

from core.connection import ConnectionStore
from core.legacy import migrate
from core.registry import ConfirmationRequired, Registry
from core.server_settings import SettingsStore


def _setup(tmp_path, env=None):
    data = tmp_path / "data"
    return (
        Registry(str(data), env={} if env is None else env),
        SettingsStore(str(data / "settings.json")),
        ConnectionStore(str(data / "connection.json")),
    )


def test_the_saved_connection_becomes_the_openai_provider(tmp_path):
    registry, settings, connection = _setup(tmp_path)
    connection.save(
        "https://api.example.com/v1/", "sk-secret-1234", "gpt-4.1-mini", 0.4, 1.6
    )

    notes = migrate(registry, settings, connection)

    [record] = registry.records()
    assert (record.id, record.kind, record.base_url) == (
        "openai",
        "openai_compat",
        "https://api.example.com/v1",
    )
    assert (record.price_in, record.price_out) == (0.4, 1.6)
    assert record.confirmed_url is None
    assert registry.key_source("openai") == "file"
    with pytest.raises(ConfirmationRequired):
        registry.client("openai")
    assert not os.path.exists(connection.path)
    assert os.path.exists(f"{connection.path}.migrated")
    assert notes == []
    assert migrate(registry, settings, connection) == []
    assert len(registry.records()) == 1


def test_the_saved_ollama_url_becomes_the_local_provider(tmp_path):
    registry, settings, connection = _setup(tmp_path)
    settings.save("http://ollama.example:11434", 300, 2)

    notes = migrate(registry, settings, connection)

    [record] = registry.records()
    assert (record.id, record.kind, record.base_url, record.source) == (
        "local",
        "ollama",
        "http://ollama.example:11434",
        "user",
    )
    assert settings.load() == {
        "ollama_base_url": None,
        "timeout_s": 300,
        "workers": 2,
    }
    assert notes == []


def test_the_environment_wins_over_the_saved_ollama_url(tmp_path):
    registry, settings, connection = _setup(
        tmp_path, {"OLLAMA_BASE_URL": "http://ollama:11434"}
    )
    settings.save("http://elsewhere.example:11434")

    notes = migrate(registry, settings, connection)

    assert [r.base_url for r in registry.records()] == ["http://ollama:11434"]
    assert settings.load()["ollama_base_url"] is None
    assert len(notes) == 1
    assert "OLLAMA_BASE_URL" in notes[0]


def test_a_connection_that_cannot_be_moved_stays_where_it_is(tmp_path):
    registry, settings, connection = _setup(tmp_path)
    connection.save("http://169.254.169.254/v1", "sk-secret-1234")

    notes = migrate(registry, settings, connection)

    assert registry.records() == []
    assert os.path.exists(connection.path)
    assert len(notes) == 1
    assert "not moved" in notes[0]


def test_there_is_nothing_to_move_on_a_fresh_install(tmp_path):
    registry, settings, connection = _setup(tmp_path)

    assert migrate(registry, settings, connection) == []
    assert registry.records() == []
