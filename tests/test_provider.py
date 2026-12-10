"""
Unit tests for the provider interface.
"""

import threading

import pytest

from core.ollama_client import OllamaClient
from core.provider import Provider, ProviderResolver, generate_options, split_params


class _Minimal(Provider):
    """A provider that implements only the two required methods."""

    def get_models(self):
        return ["m"]

    def generate(self, model, prompt, **kwargs):
        return {"success": True, "response_text": "x"}


def test_provider_cannot_be_instantiated():
    with pytest.raises(TypeError):
        Provider()


def test_a_provider_needs_both_abstract_methods():
    class OnlyModels(Provider):
        def get_models(self):
            return []

    with pytest.raises(TypeError):
        OnlyModels()


def test_optional_capabilities_have_safe_defaults():
    provider = _Minimal()

    assert provider.get_models() == ["m"]
    assert provider.unload("m") is True
    assert provider.get_model_sizes() == {}
    assert provider.get_loaded("m") is None
    assert provider.get_version() is None


def test_ollama_client_is_a_provider():
    assert issubclass(OllamaClient, Provider)


def test_only_a_local_ollama_truncates_prompts():
    assert _Minimal().truncates_prompts is False
    assert OllamaClient("http://x:1").truncates_prompts is True


def test_default_streaming_makes_one_call_and_sends_the_whole_text_as_a_token():
    tokens = []

    result = _Minimal().generate_stream("m", "hi", on_token=tokens.append)

    assert result == {"success": True, "response_text": "x"}
    assert tokens == ["x"]


def test_default_streaming_does_not_call_the_model_once_cancelled():
    cancel = threading.Event()
    cancel.set()

    result = _Minimal().generate_stream("m", "hi", cancel=cancel)

    assert result == {"success": False, "cancelled": True, "error": "Cancelled."}


def test_neutral_parameters_become_the_option_names_of_generate():
    params = {
        "max_output_tokens": 5,
        "context_length": 9,
        "temperature": 0,
        "seed": 1,
        "top_p": 0.5,
        "top_k": 3,
    }

    assert generate_options(params) == {
        "num_predict": 5,
        "num_ctx": 9,
        "temperature": 0,
        "seed": 1,
        "top_p": 0.5,
        "top_k": 3,
    }


def test_only_a_local_ollama_names_its_runtime():
    assert OllamaClient("http://x:1").runtime_name == "ollama"
    assert _Minimal().runtime_name is None


def test_split_params_separates_think_from_options():
    think, options = split_params({"max_output_tokens": 1000, "think": False})

    assert think is False
    assert options == {"num_predict": 1000}


def test_provider_resolver_maps_ids_and_rejects_unknown():
    local = _Minimal()
    remote = _Minimal()
    resolver = ProviderResolver({"local": local, "remote": remote})

    assert resolver.ids == ("local", "remote")
    assert resolver.get("local") is local
    assert resolver.get("remote") is remote
    with pytest.raises(KeyError, match="missing"):
        resolver.get("missing")
