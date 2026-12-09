"""
Unit tests for cloud models: the name rule, the lane, the confirmation and the
client. The same names as in tests/js/remote.test.ts, which has the same rule.
"""

from unittest.mock import MagicMock, patch

import pytest

from core.kinds import EXCLUSIVE, PARALLEL, Placement, is_cloud_model, placement
from core.locality import THIS_HOST, locate
from core.ollama_client import CLOUD_REFUSED, OllamaClient
from core.openai_client import OpenAIClient
from core.registry import ConfirmationRequired, InvalidProvider, Registry

CLOUD = "gpt-oss:120b-cloud"


def _registry(tmp_path, env=None):
    return Registry(str(tmp_path / "data"), env={} if env is None else env)


def _local(tmp_path, env=None):
    registry = _registry(tmp_path, env)
    registry.add("local", "ollama", "http://localhost:11434")
    return registry


def _code(call, *args, **kwargs):
    with pytest.raises(InvalidProvider) as error:
        call(*args, **kwargs)
    return error.value.code


def _response(payload):
    response = MagicMock()
    response.status_code = 200
    response.json.return_value = payload
    return response


# --- the rule and the lane --------------------------------------------------


@pytest.mark.parametrize(
    "name, expected",
    [
        ("gpt-oss:120b-cloud", True),
        ("qwen3:cloud", True),
        ("QWEN3:CLOUD", True),
        ("llama3:8b", False),
        ("cloudy:7b", False),
        ("hf.co/o/m-GGUF:Q4", False),
        ("cloud", False),
        ("", False),
    ],
)
def test_a_cloud_model_is_named_with_a_cloud_suffix(name, expected):
    assert is_cloud_model(name) is expected


def test_a_cloud_model_of_an_ollama_runs_in_the_parallel_lane():
    here = locate("http://localhost:11434")

    assert placement("ollama", here) == Placement(EXCLUSIVE, THIS_HOST)
    assert placement("ollama", here, "llama3:8b") == Placement(EXCLUSIVE, THIS_HOST)
    assert placement("ollama", here, CLOUD) == Placement(PARALLEL, None)
    # the suffix means nothing to a kind that has no cloud models behind it
    assert placement("openai_compat", here, "x-cloud") == Placement(
        EXCLUSIVE, THIS_HOST
    )


# --- the confirmation -------------------------------------------------------


def test_a_cloud_model_gets_no_client_until_its_route_is_confirmed(tmp_path):
    registry = _local(tmp_path)

    with pytest.raises(ConfirmationRequired) as error:
        registry.client("local", models=["llama3:8b", CLOUD])

    assert (error.value.provider_id, error.value.what, error.value.url) == (
        "local",
        "cloud",
        "https://ollama.com",
    )
    # a local model needs nothing, but the client then refuses a cloud model
    assert registry.client("local", models=["llama3:8b"]).allow_cloud is False

    registry.confirm("local", "cloud")

    assert _registry(tmp_path).client("local", models=[CLOUD]).allow_cloud is True


def test_the_cloud_confirmation_is_of_the_url_of_the_ollama(tmp_path):
    registry = _local(tmp_path)
    registry.confirm("local", "cloud")

    registry.update("local", {"base_url": "http://localhost:11500"})

    with pytest.raises(ConfirmationRequired):
        registry.client("local", models=[CLOUD])


def test_the_cloud_confirmation_of_an_environment_provider_follows_its_url(tmp_path):
    env = {"OLLAMA_BASE_URL": "http://ollama:11434"}
    _registry(tmp_path, env).confirm("local", "cloud")

    assert _registry(tmp_path, env).client("local", models=[CLOUD]).allow_cloud is True
    moved = {"OLLAMA_BASE_URL": "http://localhost:11434"}
    with pytest.raises(ConfirmationRequired):
        _registry(tmp_path, moved).client("local", models=[CLOUD])


def test_only_an_ollama_provider_has_cloud_models_to_confirm(tmp_path):
    registry = _registry(tmp_path)
    registry.add("vllm", "openai_compat", "http://localhost:8000/v1")

    assert _code(registry.confirm, "vllm", "cloud") == "cloud_unsupported"
    assert _code(registry.confirm, "vllm", "nope") == "confirm_unknown"
    assert _code(registry.confirm, "nope", "cloud") == "not_found"
    assert isinstance(registry.client("vllm", models=["x-cloud"]), OpenAIClient)


def test_the_direct_api_is_a_provider_with_its_own_url_and_key(tmp_path):
    registry = _registry(tmp_path)
    registry.add(
        "ollama_com", "ollama_cloud", "https://ollama.com", key="sk-ollama-1234"
    )

    with pytest.raises(ConfirmationRequired) as error:
        registry.client("ollama_com")
    assert error.value.what == "url"

    registry.confirm("ollama_com")
    client = registry.client("ollama_com", models=["gpt-oss:120b"])

    assert isinstance(client, OllamaClient)
    assert (client.base_url, client.api_key, client.hosted) == (
        "https://ollama.com",
        "sk-ollama-1234",
        True,
    )


# --- the client -------------------------------------------------------------


@patch("core.ollama_client.requests.post")
def test_a_client_that_was_not_allowed_never_sends_a_cloud_model(mock_post):
    client = OllamaClient("http://x:1", allow_cloud=False)

    answered = client.generate(CLOUD, "hi")
    streamed = client.generate_stream("qwen3:cloud", "hi")

    assert answered == streamed == {"success": False, "error": CLOUD_REFUSED}
    mock_post.assert_not_called()


@patch("core.ollama_client.requests.post")
def test_a_client_that_was_allowed_sends_a_cloud_model(mock_post):
    mock_post.return_value = _response({"response": "x"})

    result = OllamaClient("http://x:1", allow_cloud=True).generate(CLOUD, "hi")

    assert result["success"] is True
    mock_post.assert_called_once()


@patch("core.ollama_client.requests.get")
@patch("core.ollama_client.requests.post")
def test_a_cloud_model_is_never_unloaded_or_metered(mock_post, mock_get):
    client = OllamaClient("http://x:1")

    assert client.unload(CLOUD) is True
    assert client.get_loaded(CLOUD) is None

    mock_post.assert_not_called()
    mock_get.assert_not_called()


@patch("core.ollama_client.requests.get")
@patch("core.ollama_client.requests.post")
def test_the_hosted_api_sends_its_key_and_never_loads_or_unloads(mock_post, mock_get):
    mock_get.return_value = _response({"models": [{"name": "gpt-oss:120b"}]})
    client = OllamaClient("https://ollama.com", "sk-ollama-1234", hosted=True)

    assert client.get_models() == ["gpt-oss:120b"]
    assert mock_get.call_args.kwargs["headers"] == {
        "Authorization": "Bearer sk-ollama-1234"
    }
    assert client.unload("gpt-oss:120b") is True
    assert client.get_loaded("gpt-oss:120b") is None
    mock_post.assert_not_called()


@patch("core.ollama_client.requests.get")
def test_a_client_without_a_key_sends_no_authorization(mock_get):
    mock_get.return_value = _response({"models": []})

    OllamaClient("http://x:1").get_models()

    assert mock_get.call_args.kwargs["headers"] == {}


def test_a_client_never_shows_its_key():
    assert "sk-secret" not in repr(OllamaClient("http://x:1", "sk-secret-1234"))
