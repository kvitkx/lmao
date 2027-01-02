"""
Unit tests for the provider registry endpoints. Nothing talks to a real server.
"""

from unittest.mock import patch

import pytest

from core.llamacpp_client import LlamaCppProvider
from core.ollama_client import OllamaClient
from core.openai_client import OpenAIClient
from core.registry import Registry

PUBLIC = "https://api.example.com/v1"
LOCAL = {"id": "vllm", "kind": "openai_compat", "base_url": "http://localhost:8000/v1"}
REPORT = {"ok": True, "checks": []}
LLAMA = {"id": "llama", "kind": "llama_cpp", "base_url": "http://localhost:8080"}
LISTED = {"ok": True, "checks": [{"key": "models", "state": "done"}]}
UNLISTED = {"ok": False, "checks": [{"key": "models", "state": "error"}]}


@pytest.fixture
def providers(services, tmp_path):
    """An empty registry: the real one may hold providers of the environment."""
    services.providers = Registry(str(tmp_path / "data"), env={})
    return services.providers


def _add(client, **body):
    response = client.post("/api/providers", json=body)
    assert response.status_code == 201, response.get_json()
    return response.get_json()["provider"]


# --- connect, list, edit, remove --------------------------------------------


def test_nothing_is_connected_at_first(client, providers):
    body = client.get("/api/providers").get_json()

    assert body["providers"] == []
    assert body["problems"] == {}
    assert [(k["name"], k["connected"], k["addable"]) for k in body["kinds"]] == [
        ("ollama", False, True),
        ("llama_cpp", False, True),
        ("openai_compat", False, True),
    ]


def test_a_provider_is_connected_and_its_key_never_comes_back(client, providers):
    response = client.post(
        "/api/providers", json={**LOCAL, "label": "vLLM", "key": "sk-secret-1234"}
    )

    assert response.status_code == 201
    view = response.get_json()["provider"]
    assert (view["id"], view["label"], view["source"], view["locked"]) == (
        "vllm",
        "vLLM",
        "user",
        False,
    )
    assert (view["exposure"], view["private"], view["lane"], view["group"]) == (
        "loopback",
        True,
        "exclusive",
        "this_host",
    )
    assert view["confirmed"] is True
    assert view["cloud_confirmed"] is None
    assert view["key"] == {
        "source": "file",
        "last4": "1234",
        "env": "LMAO_SECRET_VLLM",
        "secret_error": None,
    }
    listed = client.get("/api/providers")
    assert b"sk-secret" not in response.data
    assert b"sk-secret" not in listed.data
    assert listed.get_json()["providers"] == [view]


def test_a_lane_chosen_by_the_user_overrides_the_address(client, providers):
    view = _add(client, **LOCAL, lane="parallel")

    assert (view["lane"], view["group"], view["lane_override"]) == (
        "parallel",
        None,
        "parallel",
    )
    refused = client.post("/api/providers", json={**LOCAL, "id": "b", "lane": "fast"})
    assert (refused.status_code, refused.get_json()["code"]) == (400, "lane_invalid")


@pytest.mark.parametrize(
    "body, code",
    [
        ({}, "id_invalid"),
        ({**LOCAL, "kind": "nope"}, "kind_unknown"),
        ({**LOCAL, "base_url": "ftp://x"}, "url_scheme"),
        ({**LOCAL, "base_url": "http://169.254.169.254/v1"}, "url_link_local"),
        ({**LOCAL, "key": "with space"}, "key_characters"),
        ({**LOCAL, "price_in": 1}, "price_pair"),
    ],
)
def test_a_bad_provider_is_refused_with_its_reason(client, providers, body, code):
    response = client.post("/api/providers", json=body)

    assert response.status_code == 400
    assert response.get_json()["code"] == code
    assert response.get_json()["error"]
    assert providers.records() == []


def test_an_id_and_a_single_kind_are_taken_once(client, providers):
    _add(client, id="local", kind="ollama", base_url="http://localhost:11434")

    same_id = client.post("/api/providers", json={**LOCAL, "id": "local"})
    same_kind = client.post(
        "/api/providers",
        json={"id": "other", "kind": "ollama", "base_url": "http://localhost:1"},
    )

    assert (same_id.status_code, same_id.get_json()["code"]) == (409, "id_taken")
    assert (same_kind.status_code, same_kind.get_json()["code"]) == (409, "kind_taken")
    kinds = client.get("/api/providers").get_json()["kinds"]
    assert [(k["name"], k["addable"]) for k in kinds][:2] == [
        ("ollama", False),
        ("llama_cpp", True),
    ]


def test_a_provider_is_edited_and_a_new_url_is_not_confirmed(client, providers):
    _add(
        client, id="openai", kind="openai_compat", base_url=PUBLIC, key="sk-secret-1234"
    )
    client.post("/api/providers/openai/confirm")

    renamed = client.patch(
        "/api/providers/openai",
        json={"label": "OpenAI", "price_in": 0.4, "price_out": 1.6},
    ).get_json()["provider"]
    moved = client.patch(
        "/api/providers/openai", json={"base_url": "https://other.example.com/v1"}
    ).get_json()["provider"]

    assert (renamed["label"], renamed["price_in"], renamed["price_out"]) == (
        "OpenAI",
        0.4,
        1.6,
    )
    assert (renamed["confirmed"], renamed["key"]["source"]) == (True, "file")
    assert (moved["confirmed"], moved["key"]["source"]) == (False, None)
    assert client.patch("/api/providers/nope", json={}).status_code == 404


def test_a_provider_is_disconnected(client, providers):
    _add(client, **LOCAL, key="sk-secret-1234")

    removed = client.delete("/api/providers/vllm")
    again = client.delete("/api/providers/vllm")

    assert removed.get_json() == {"id": "vllm"}
    assert (again.status_code, again.get_json()["code"]) == (404, "not_found")
    assert client.get("/api/providers").get_json()["providers"] == []
    assert providers.key_source("vllm") is None


def test_a_provider_of_the_environment_is_locked(client, services, tmp_path):
    env = {"OLLAMA_BASE_URL": "http://ollama:11434", "LLAMACPP_BASE_URL": "ftp://x"}
    services.providers = Registry(str(tmp_path / "data"), env=env)

    body = client.get("/api/providers").get_json()
    [view] = body["providers"]

    assert (view["id"], view["source"], view["locked"], view["exposure"]) == (
        "local",
        "env",
        True,
        "host",
    )
    assert view["confirmed"] is True
    assert body["problems"] == {
        "llamacpp": "Field 'LLAMACPP_BASE_URL' must start with http:// or https://."
    }
    patched = client.patch(
        "/api/providers/local", json={"label": "x", "lane": "parallel"}
    )
    deleted = client.delete("/api/providers/local")
    edited = patched.get_json()["provider"]
    assert patched.status_code == 200
    assert (edited["label"], edited["lane"], edited["lane_override"]) == (
        "x",
        "parallel",
        "parallel",
    )
    assert (deleted.status_code, deleted.get_json()["code"]) == (409, "locked")


def test_a_foreign_origin_cannot_change_the_providers(client, providers):
    response = client.post(
        "/api/providers", json=LOCAL, headers={"Origin": "http://evil.example"}
    )

    assert response.status_code == 403
    assert providers.records() == []


# --- confirmation and models ------------------------------------------------


def test_a_network_provider_is_not_called_until_it_is_confirmed(client, providers):
    view = _add(client, id="openai", kind="openai_compat", base_url=PUBLIC)
    assert (view["exposure"], view["confirmed"], view["lane"], view["group"]) == (
        "network",
        False,
        "parallel",
        None,
    )

    with patch.object(OpenAIClient, "get_models", return_value=["a"]) as get_models:
        blocked = client.get("/api/providers/openai/models")
        get_models.assert_not_called()
        confirmed = client.post("/api/providers/openai/confirm")
        allowed = client.get("/api/providers/openai/models")

    assert blocked.status_code == 409
    assert blocked.get_json()["code"] == "confirmation_required"
    assert (
        blocked.get_json()["provider"],
        blocked.get_json()["what"],
        blocked.get_json()["url"],
    ) == ("openai", "url", PUBLIC)
    assert confirmed.get_json()["provider"]["confirmed"] is True
    assert allowed.get_json() == {"models": [{"name": "a", "cloud": False}]}


def test_the_models_of_an_ollama_say_which_ones_run_in_the_cloud(client, providers):
    _add(client, id="local", kind="ollama", base_url="http://localhost:11434")
    _add(client, **LOCAL)
    names = ["llama3:8b", "gpt-oss:120b-cloud", "qwen3:cloud", "cloudy:7b"]

    with (
        patch.object(OllamaClient, "get_models", return_value=names),
        patch.object(OpenAIClient, "get_models", return_value=["x-cloud"]),
    ):
        ollama = client.get("/api/providers/local/models").get_json()
        other = client.get("/api/providers/vllm/models").get_json()

    assert [(m["name"], m["cloud"]) for m in ollama["models"]] == [
        ("llama3:8b", False),
        ("gpt-oss:120b-cloud", True),
        ("qwen3:cloud", True),
        ("cloudy:7b", False),
    ]
    assert other == {"models": [{"name": "x-cloud", "cloud": False}]}
    assert client.get("/api/providers/nope/models").status_code == 404


@pytest.mark.parametrize(
    "what, code",
    [("nope", "confirm_unknown"), ("cloud", "cloud_unsupported")],
)
def test_a_confirmation_the_provider_cannot_take_is_refused(
    client, providers, what, code
):
    _add(client, **LOCAL)

    response = client.post("/api/providers/vllm/confirm", json={"what": what})

    assert response.status_code == 400
    assert response.get_json()["code"] == code


# --- the test ---------------------------------------------------------------


def test_the_test_runs_the_check_that_fits(client, providers):
    _add(client, **LOCAL)

    with (
        patch("api.registry.check_models", return_value=REPORT) as only_models,
        patch("api.registry.run_candidate_preflight", return_value=REPORT) as candidate,
        patch("api.registry.run_preflight", return_value=REPORT) as judge,
    ):
        bare = client.post("/api/providers/vllm/test")
        default = client.post("/api/providers/vllm/test", json={"model": " m "})
        as_judge = client.post(
            "/api/providers/vllm/test", json={"model": "m", "profile": "judge"}
        )

    assert (only_models.call_count, candidate.call_count, judge.call_count) == (1, 1, 1)
    assert isinstance(candidate.call_args.args[0], OpenAIClient)
    assert candidate.call_args.args[1] == "m"
    assert bare.get_json() == {**REPORT, "version": None, "warnings": []}
    assert default.status_code == as_judge.status_code == 200


@pytest.mark.parametrize(
    "body",
    [{"model": 5}, {"model": "  "}, {"profile": "nope"}, [1]],
)
def test_a_bad_test_request_is_refused(client, providers, body):
    _add(client, **LOCAL)

    response = client.post("/api/providers/vllm/test", json=body)

    assert response.status_code == 400
    assert response.get_json()["error"]


def test_a_network_provider_is_not_tested_before_it_is_confirmed(client, providers):
    _add(client, id="openai", kind="openai_compat", base_url=PUBLIC)

    with patch("api.registry.check_models", return_value=REPORT) as only_models:
        response = client.post("/api/providers/openai/test")

    assert response.status_code == 409
    only_models.assert_not_called()


def test_a_cloud_model_is_not_tested_before_its_route_is_confirmed(client, providers):
    _add(client, id="local", kind="ollama", base_url="http://localhost:11434")

    with (
        patch("api.registry.run_candidate_preflight", return_value=REPORT) as run,
        patch.object(OllamaClient, "get_version", return_value="0.40.18"),
    ):
        blocked = client.post(
            "/api/providers/local/test", json={"model": "gpt-oss:120b-cloud"}
        )
        run.assert_not_called()
        confirmed = client.post("/api/providers/local/confirm", json={"what": "cloud"})
        done = client.post(
            "/api/providers/local/test", json={"model": "gpt-oss:120b-cloud"}
        )

    assert blocked.status_code == 409
    assert (blocked.get_json()["what"], blocked.get_json()["url"]) == (
        "cloud",
        "https://ollama.com",
    )
    assert confirmed.get_json()["provider"]["cloud_confirmed"] is True
    assert done.get_json() == {**REPORT, "version": "0.40.18", "warnings": []}
    assert run.call_args.args[0].allow_cloud is True
    assert run.call_args.args[1] == "gpt-oss:120b-cloud"


# --- the test leaves the server as it found it ------------------------------


def _test_llama(client, report, unloaded=True):
    _add(client, **LLAMA)
    with (
        patch("api.registry.run_candidate_preflight", return_value=report),
        patch.object(LlamaCppProvider, "unload", return_value=unloaded) as unload,
        patch.object(LlamaCppProvider, "warnings", return_value=[]),
        patch.object(LlamaCppProvider, "get_version", return_value=None),
    ):
        response = client.post("/api/providers/llama/test", json={"model": "m"})
    return response, unload


def test_a_model_the_test_loaded_is_unloaded_afterwards(client, providers):
    response, unload = _test_llama(client, LISTED)

    assert response.get_json()["warnings"] == []
    unload.assert_called_once_with("m")


def test_a_model_that_stays_loaded_is_a_warning_not_a_failure(client, providers):
    response, _ = _test_llama(client, LISTED, unloaded=False)

    assert response.status_code == 200
    assert response.get_json()["ok"] is True
    [warning] = response.get_json()["warnings"]
    assert "stays loaded" in warning


def test_nothing_is_unloaded_when_the_model_was_not_listed(client, providers):
    _, unload = _test_llama(client, UNLISTED)

    unload.assert_not_called()


def test_a_cloud_model_and_a_kind_that_cannot_unload_are_left_alone(client, providers):
    _add(client, id="local", kind="ollama", base_url="http://localhost:11434")
    _add(client, **LOCAL)
    client.post("/api/providers/local/confirm", json={"what": "cloud"})

    with (
        patch("api.registry.run_candidate_preflight", return_value=LISTED),
        patch.object(OllamaClient, "get_version", return_value=None),
        patch.object(OllamaClient, "unload") as ollama_unload,
        patch.object(OpenAIClient, "unload") as openai_unload,
    ):
        cloud = client.post(
            "/api/providers/local/test", json={"model": "gpt-oss:120b-cloud"}
        )
        remote = client.post("/api/providers/vllm/test", json={"model": "m"})

    assert cloud.status_code == remote.status_code == 200
    ollama_unload.assert_not_called()
    openai_unload.assert_not_called()


def test_broken_mounted_secret_does_not_break_provider_list(
    client, tmp_path, monkeypatch
):
    sdir = tmp_path / "secrets"
    sdir.mkdir()
    (sdir / "LMAO_SECRET_GOOD").write_bytes(b"sk-good-5678\n")
    (sdir / "LMAO_SECRET_BAD").write_bytes(b"sk-bad\nnewline")
    monkeypatch.setenv("LMAO_SECRETS_DIR", str(sdir))

    _add(client, id="good", kind="openai_compat", base_url="http://localhost:8000/v1")
    _add(client, id="bad", kind="openai_compat", base_url="http://localhost:8001/v1")

    response = client.get("/api/providers")
    assert response.status_code == 200
    by_id = {p["id"]: p for p in response.get_json()["providers"]}

    assert by_id["good"]["key"] == {
        "source": "secrets_dir",
        "last4": "5678",
        "env": "LMAO_SECRET_GOOD",
        "secret_error": None,
    }
    assert by_id["bad"]["key"]["source"] == "secrets_dir"
    assert by_id["bad"]["key"]["last4"] == ""
    assert by_id["bad"]["key"]["env"] == "LMAO_SECRET_BAD"
    assert by_id["bad"]["key"]["secret_error"] == (
        "LMAO_SECRET_BAD is empty or contains invalid characters"
    )
    assert "sk-bad" not in response.get_data(as_text=True)


def test_broken_secrets_dir_does_not_affect_ollama(client, tmp_path, monkeypatch):
    monkeypatch.setenv("LMAO_SECRETS_DIR", str(tmp_path / "missing"))
    _add(client, id="box", kind="ollama", base_url="http://localhost:11434")

    with patch.object(OllamaClient, "get_models", return_value=["m"]):
        models = client.get("/api/providers/box/models")
    listed = client.get("/api/providers").get_json()["providers"]

    assert models.status_code == 200
    key = next(p for p in listed if p["id"] == "box")["key"]
    assert key["source"] is None
    assert key["secret_error"] is None


def test_broken_secrets_dir_is_reported_as_json(client, tmp_path, monkeypatch):
    monkeypatch.setenv("LMAO_SECRETS_DIR", str(tmp_path / "missing"))
    _add(client, id="vllm", kind="openai_compat", base_url="http://localhost:8000/v1")

    responses = [
        client.get("/api/providers/vllm/models"),
        client.post("/api/providers/vllm/test", json={}),
        client.patch("/api/providers/vllm", json={"key": "sk-test-1234"}),
    ]

    for response in responses:
        assert response.status_code == 500
        assert response.get_json()["code"] == "secret_error"
        assert "sk-test-1234" not in response.get_data(as_text=True)
