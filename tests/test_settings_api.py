"""
Unit tests for the server-level settings and their endpoints.
"""

import json
from unittest.mock import MagicMock, patch

import pytest

from core.server_settings import InvalidSettings, SettingsStore, effective_ollama_url
from core.settings import describe

NOTHING = {"ollama_base_url": None, "timeout_s": None, "workers": None}


@pytest.fixture
def store(tmp_path):
    return SettingsStore(str(tmp_path / "data" / "settings.json"))


# --- the store --------------------------------------------------------------


def test_nothing_is_saved_by_default(store):
    assert store.load() == NOTHING


def test_save_normalizes_the_url_and_load_reads_it_back(store):
    saved = store.save(" http://ollama:11434/ ", 300, 2)

    assert saved == {
        "ollama_base_url": "http://ollama:11434",
        "timeout_s": 300,
        "workers": 2,
    }
    assert store.load() == saved


def test_a_missing_value_is_cleared_and_saving_nothing_removes_the_file(store):
    store.save("http://ollama:11434", 300, 2)

    store.save(workers=3)
    assert store.load() == {**NOTHING, "workers": 3}
    store.save()

    assert store.load() == NOTHING
    assert not (store.path and __import__("os").path.exists(store.path))


@pytest.mark.parametrize(
    "kwargs",
    [
        {"ollama_base_url": "ftp://ollama"},
        {"ollama_base_url": 5},
        {"timeout_s": 0},
        {"timeout_s": 86_401},
        {"timeout_s": "5"},
        {"workers": 0},
        {"workers": 257},
        {"workers": True},
        {"workers": 1.5},
    ],
)
def test_save_rejects_an_unusable_value_and_saves_nothing(store, kwargs):
    with pytest.raises(InvalidSettings):
        store.save(**kwargs)

    assert store.load() == NOTHING


def test_the_error_names_the_field_of_the_settings(store):
    with pytest.raises(InvalidSettings, match="'ollama_base_url' must start with"):
        store.save("ftp://ollama")


def test_a_damaged_file_or_value_counts_as_not_saved(store):
    store.save("http://ollama:11434", 300, 2)
    with open(store.path, "w", encoding="utf-8") as f:
        json.dump({"ollama_base_url": 5, "timeout_s": "x", "workers": 0}, f)

    assert store.load() == NOTHING


def test_the_url_in_use_is_the_saved_one_then_the_environment_then_the_default(
    monkeypatch,
):
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://env:11434")
    assert effective_ollama_url("http://saved:11434") == "http://saved:11434"
    assert effective_ollama_url(None) == "http://env:11434"
    monkeypatch.delenv("OLLAMA_BASE_URL")
    assert effective_ollama_url(None) == "http://localhost:11434"


def test_the_registry_marks_what_belongs_to_the_server():
    levels = {(e["scope"], e["key"]): e["level"] for e in describe()}

    assert levels[("execution", "workers")] == "server"
    assert levels[("execution", "timeout_s")] == "server"
    assert levels[("execution", "retries")] == "run"
    assert levels[("candidate", "temperature")] == "run"
    assert json.dumps(describe())


# --- the endpoints ----------------------------------------------------------


def test_get_settings_returns_the_values_and_the_registry(client, services):
    body = client.get("/api/settings").get_json()

    assert body["ollama"]["base_url"] == services.ollama.base_url
    assert body["ollama"]["saved"] is None
    assert body["ollama"]["env"] == "OLLAMA_BASE_URL"
    assert body["ollama"]["default"] == "http://localhost:11434"
    assert body["execution"] == {"timeout_s": None, "workers": None}
    assert body["registry"] == describe()


def test_put_settings_saves_them_and_switches_the_client(client, services):
    response = client.put(
        "/api/settings",
        json={
            "ollama_base_url": "http://ollama:11434/",
            "timeout_s": 300,
            "workers": 2,
        },
    )

    assert response.status_code == 200
    body = response.get_json()
    assert body["ollama"]["saved"] == "http://ollama:11434"
    assert body["execution"] == {"timeout_s": 300, "workers": 2}
    assert services.ollama.base_url == "http://ollama:11434"
    assert services.settings_store.load()["workers"] == 2


def test_put_settings_clears_what_is_missing(client, services):
    client.put("/api/settings", json={"workers": 2, "timeout_s": 300})

    body = client.put("/api/settings", json={"workers": 3}).get_json()

    assert body["execution"] == {"timeout_s": None, "workers": 3}


@pytest.mark.parametrize(
    "body",
    [{"ollama_base_url": "nope"}, {"timeout_s": 0}, {"workers": "many"}],
)
def test_put_settings_rejects_a_bad_value(client, services, body):
    before = services.ollama.base_url

    response = client.put("/api/settings", json=body)

    assert response.status_code == 400
    assert response.get_json()["error"]
    assert services.ollama.base_url == before
    assert services.settings_store.load() == NOTHING


def test_put_settings_rejects_a_non_object(client):
    response = client.put("/api/settings", json=[1])

    assert response.status_code == 400
    assert response.get_json() == {"error": "Invalid JSON payload"}


def test_settings_cannot_change_while_a_run_is_in_progress(client, registry, services):
    registry.add("live")

    put = client.put("/api/settings", json={"workers": 2})
    delete = client.delete("/api/settings")

    assert put.status_code == delete.status_code == 409
    assert services.settings_store.load() == NOTHING


def test_reset_goes_back_to_the_environment(client, services, monkeypatch):
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://env:11434")
    client.put("/api/settings", json={"ollama_base_url": "http://saved:11434"})
    assert services.ollama.base_url == "http://saved:11434"

    body = client.delete("/api/settings").get_json()

    assert services.ollama.base_url == "http://env:11434"
    assert body["ollama"]["saved"] is None
    assert body["ollama"]["env_value"] == "http://env:11434"


def test_the_test_reports_the_version_and_the_models(client, services):
    with (
        patch.object(services.ollama, "get_version", return_value="0.40.18"),
        patch.object(services.ollama, "get_models", return_value=["a", "b"]),
    ):
        body = client.post("/api/settings/test").get_json()

    assert (body["ok"], body["version"], body["models"]) == (True, "0.40.18", 2)
    assert body["url"] == services.ollama.base_url
    assert isinstance(body["ms"], int)


def test_the_test_of_an_unreachable_ollama_is_a_result_not_an_error(client, services):
    with (
        patch.object(services.ollama, "get_version", return_value=None),
        patch.object(services.ollama, "get_models", return_value=[]),
    ):
        response = client.post("/api/settings/test")

    assert response.status_code == 200
    assert (response.get_json()["ok"], response.get_json()["models"]) == (False, 0)


def test_a_new_run_gets_the_saved_limits_and_returns_its_question_ids(
    client, services, local
):
    services.spawn = MagicMock()
    services.settings_store.save(timeout_s=45, workers=2)
    payload = {
        "judge_provider": "local",
        "judge": "j",
        "candidate_provider": "local",
        "candidates": ["m"],
        "test_cases": [{"question": "Q"}],
    }

    with patch("core.ollama_client.OllamaClient.get_models", return_value=["j", "m"]):
        response = client.post("/api/evaluate", json=payload)

    assert response.status_code == 202
    assert response.get_json()["questions"] == ["q1"]
    project = services.spawn.call_args.args[3]
    assert (project.execution.timeout_s, project.execution.workers) == (45, 2)
