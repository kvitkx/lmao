"""
Unit tests for the one-time move of the old saved values into the registry.
"""

import json
import os

import pytest

from core.legacy import migrate
from core.registry import ConfirmationRequired, Registry

CONNECTION = {
    "base_url": "https://api.example.com/v1/",
    "api_key": "sk-secret-1234",
    "model": "gpt-4.1-mini",
    "price_in": 0.4,
    "price_out": 1.6,
}


def _setup(tmp_path, env=None):
    data = tmp_path / "data"
    data.mkdir()
    return Registry(str(data), env={} if env is None else env), data


def _write(path, values):
    path.write_text(json.dumps(values), encoding="utf-8")


def test_the_saved_connection_becomes_the_openai_provider(tmp_path):
    registry, data = _setup(tmp_path)
    _write(data / "connection.json", CONNECTION)

    notes = migrate(registry, str(data))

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
    assert not os.path.exists(data / "connection.json")
    assert os.path.exists(data / "connection.json.migrated")
    assert notes == []
    assert migrate(registry, str(data)) == []
    assert len(registry.records()) == 1


def test_a_key_of_the_environment_replaces_the_saved_one(tmp_path):
    registry, data = _setup(tmp_path, {"LMAO_SECRET_OPENAI": "sk-env-1111"})
    _write(data / "connection.json", CONNECTION)

    assert migrate(registry, str(data)) == []

    assert registry.key_source("openai") == "env"
    assert not os.path.exists(data / "secrets.json")


def test_the_saved_ollama_url_becomes_the_local_provider(tmp_path):
    registry, data = _setup(tmp_path)
    _write(
        data / "settings.json",
        {
            "ollama_base_url": "http://ollama.example:11434",
            "timeout_s": 300,
            "workers": 2,
        },
    )

    notes = migrate(registry, str(data))

    [record] = registry.records()
    assert (record.id, record.kind, record.base_url, record.source) == (
        "local",
        "ollama",
        "http://ollama.example:11434",
        "user",
    )
    assert json.loads((data / "settings.json").read_text()) == {
        "timeout_s": 300,
        "workers": 2,
    }
    assert notes == []
    assert migrate(registry, str(data)) == []


def test_the_environment_wins_over_the_saved_ollama_url(tmp_path):
    registry, data = _setup(tmp_path, {"OLLAMA_BASE_URL": "http://ollama:11434"})
    _write(
        data / "settings.json", {"ollama_base_url": "http://elsewhere.example:11434"}
    )

    notes = migrate(registry, str(data))

    assert [r.base_url for r in registry.records()] == ["http://ollama:11434"]
    assert not os.path.exists(data / "settings.json")
    assert len(notes) == 1
    assert "OLLAMA_BASE_URL" in notes[0]
    assert migrate(registry, str(data)) == []


def test_a_connection_that_cannot_be_moved_stays_where_it_is(tmp_path):
    registry, data = _setup(tmp_path)
    _write(
        data / "connection.json",
        {**CONNECTION, "base_url": "http://169.254.169.254/v1"},
    )

    notes = migrate(registry, str(data))

    assert registry.records() == []
    assert os.path.exists(data / "connection.json")
    assert len(notes) == 1
    assert "not moved" in notes[0]


def test_damaged_files_are_left_alone(tmp_path):
    registry, data = _setup(tmp_path)
    (data / "connection.json").write_text("{nope")
    (data / "settings.json").write_text("[1]")

    assert migrate(registry, str(data)) == []
    assert registry.records() == []


def test_there_is_nothing_to_move_on_a_fresh_install(tmp_path):
    registry, data = _setup(tmp_path)

    assert migrate(registry, str(data)) == []
    assert registry.records() == []
