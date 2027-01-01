"""
Unit tests for the server-level settings and their endpoints.
"""

import json
import os
from unittest.mock import MagicMock, patch

import pytest
from payloads import judged

from core.server_settings import InvalidSettings, SettingsStore
from core.settings import describe

NOTHING = {"timeout_s": None, "workers": None}


@pytest.fixture
def store(tmp_path):
    return SettingsStore(str(tmp_path / "data" / "settings.json"))


# --- the store --------------------------------------------------------------


def test_nothing_is_saved_by_default(store):
    assert store.load() == NOTHING


def test_save_and_load_read_the_values_back(store):
    saved = store.save(300, 2)

    assert saved == {"timeout_s": 300, "workers": 2}
    assert store.load() == saved


def test_a_missing_value_is_cleared_and_saving_nothing_removes_the_file(store):
    store.save(300, 2)

    store.save(workers=3)
    assert store.load() == {"timeout_s": None, "workers": 3}
    store.save()

    assert store.load() == NOTHING
    assert not os.path.exists(store.path)


@pytest.mark.parametrize(
    "kwargs",
    [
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


def test_a_damaged_file_or_value_counts_as_not_saved(store):
    store.save(300, 2)
    with open(store.path, "w", encoding="utf-8") as f:
        json.dump({"timeout_s": "x", "workers": 0}, f)

    assert store.load() == NOTHING


def test_the_registry_marks_what_belongs_to_the_server():
    levels = {(e["scope"], e["key"]): e["level"] for e in describe()}

    assert levels[("execution", "workers")] == "server"
    assert levels[("execution", "timeout_s")] == "server"
    assert levels[("execution", "retries")] == "run"
    assert levels[("candidate", "temperature")] == "run"
    assert json.dumps(describe())


# --- the endpoints ----------------------------------------------------------


def test_get_settings_returns_the_values_and_the_registry(client):
    body = client.get("/api/settings").get_json()

    assert body["execution"] == NOTHING
    assert body["registry"] == describe()
    assert "ollama" not in body


def test_put_settings_saves_them(client, services):
    response = client.put("/api/settings", json={"timeout_s": 300, "workers": 2})

    assert response.status_code == 200
    assert response.get_json()["execution"] == {"timeout_s": 300, "workers": 2}
    assert services.settings_store.load()["workers"] == 2


def test_put_settings_clears_what_is_missing(client):
    client.put("/api/settings", json={"workers": 2, "timeout_s": 300})

    body = client.put("/api/settings", json={"workers": 3}).get_json()

    assert body["execution"] == {"timeout_s": None, "workers": 3}


def test_the_address_of_ollama_is_not_a_setting_any_more(client, services):
    response = client.put(
        "/api/settings", json={"ollama_base_url": "http://ollama:11434", "workers": 2}
    )

    assert response.status_code == 200
    assert "ollama" not in response.get_json()
    assert services.settings_store.load() == {"timeout_s": None, "workers": 2}
    assert services.providers.records() == []


@pytest.mark.parametrize("body", [{"timeout_s": 0}, {"workers": "many"}])
def test_put_settings_rejects_a_bad_value(client, services, body):
    response = client.put("/api/settings", json=body)

    assert response.status_code == 400
    assert response.get_json()["error"]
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


def test_reset_forgets_every_saved_value(client, services):
    client.put("/api/settings", json={"workers": 2, "timeout_s": 300})

    body = client.delete("/api/settings").get_json()

    assert body["execution"] == NOTHING
    assert services.settings_store.load() == NOTHING


def test_a_new_run_gets_the_saved_limits_and_returns_its_question_ids(
    client, services, local
):
    services.spawn = MagicMock()
    services.settings_store.save(timeout_s=45, workers=2)
    payload = judged(
        {
            "judge_provider": "local",
            "judge": "j",
            "candidate_provider": "local",
            "candidates": ["m"],
            "test_cases": [{"question": "Q"}],
        }
    )

    with patch("core.ollama_client.OllamaClient.get_models", return_value=["j", "m"]):
        response = client.post("/api/evaluate", json=payload)

    assert response.status_code == 202
    assert response.get_json()["questions"] == ["q1"]
    project = services.spawn.call_args.args[3]
    assert (project.execution.timeout_s, project.execution.workers) == (45, 2)
