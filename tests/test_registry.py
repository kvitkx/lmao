"""
Unit tests for the provider registry, the keys and the destination guard.
"""

import json
import os
import stat
from concurrent.futures import ThreadPoolExecutor

import pytest

from core.kinds import PROVIDER_KINDS
from core.llamacpp_client import LlamaCppProvider
from core.ollama_client import OllamaClient
from core.openai_client import OpenAIClient
from core.registry import (
    ConfirmationRequired,
    InvalidProvider,
    ProviderRecord,
    Registry,
)

ENV = {
    "OLLAMA_BASE_URL": "http://ollama:11434",
    "LLAMACPP_BASE_URL": "http://llamacpp:8080/",
}
PUBLIC = "https://api.example.com/v1"


def _registry(tmp_path, env=None):
    return Registry(str(tmp_path / "data"), env={} if env is None else env)


def _code(call, *args, **kwargs):
    with pytest.raises(InvalidProvider) as error:
        call(*args, **kwargs)
    return error.value.code


# --- providers --------------------------------------------------------------


def test_there_is_no_provider_until_one_is_connected(tmp_path):
    assert _registry(tmp_path).records() == []


def test_a_provider_is_saved_and_its_key_goes_to_another_file(tmp_path):
    registry = _registry(tmp_path)

    record = registry.add(
        "vllm",
        "openai_compat",
        "http://localhost:8000/v1/",
        label="vLLM",
        key="sk-secret-1234",
    )

    assert record == ProviderRecord(
        "vllm", "openai_compat", "http://localhost:8000/v1", "vLLM"
    )
    again = _registry(tmp_path)
    assert again.records() == [record]
    assert again.key_source("vllm") == "file"
    data = tmp_path / "data"
    assert "sk-secret" not in (data / "providers.json").read_text()
    assert "sk-secret-1234" in (data / "secrets.json").read_text()
    for name in ("providers.json", "secrets.json"):
        assert stat.S_IMODE(os.stat(data / name).st_mode) == 0o600
    assert sorted(path.name for path in data.iterdir()) == [
        "providers.json",
        "secrets.json",
    ]


@pytest.mark.parametrize(
    "provider_id", ["", "1a", "A", "a-b", "a b", "a" * 33, 5, None]
)
def test_an_id_must_be_a_short_lowercase_name(tmp_path, provider_id):
    registry = _registry(tmp_path)

    assert _code(registry.add, provider_id, "openai_compat", PUBLIC) == "id_invalid"
    assert registry.records() == []


@pytest.mark.parametrize("kind", ["nope", "", None, ["ollama"], 5])
def test_the_kind_must_be_a_known_one(tmp_path, kind):
    assert _code(_registry(tmp_path).add, "p", kind, PUBLIC) == "kind_unknown"


def test_an_id_is_taken_once_and_some_kinds_can_be_connected_once(tmp_path):
    registry = _registry(tmp_path)
    registry.add("daemon", "ollama", "http://localhost:11434")
    registry.add("a", "openai_compat", "http://localhost:8000/v1")

    assert _code(registry.add, "a", "openai_compat", PUBLIC) == "id_taken"
    assert (
        _code(registry.add, "daemon2", "ollama", "http://localhost:11434")
        == "kind_taken"
    )
    registry.add("b", "openai_compat", "http://localhost:8001/v1")
    assert [r.id for r in registry.records()] == ["daemon", "a", "b"]


def test_a_refused_provider_leaves_nothing_behind(tmp_path):
    registry = _registry(tmp_path)

    assert (
        _code(registry.add, "p", "openai_compat", PUBLIC, key="sk with space")
        == "key_characters"
    )
    assert _code(registry.add, "p", "openai_compat", "ftp://x") == "url_scheme"
    assert _code(registry.add, "p", "openai_compat", PUBLIC, price_in=1) == "price_pair"
    assert registry.records() == []
    assert not (tmp_path / "data" / "secrets.json").exists()


def test_a_provider_can_be_renamed_and_repriced(tmp_path):
    registry = _registry(tmp_path)
    registry.add("openai", "openai_compat", PUBLIC, price_in=0.4, price_out=1.6)

    renamed = registry.update("openai", {"label": "OpenAI"})
    cleared = registry.update("openai", {"price_in": None, "price_out": None})

    assert (renamed.label, renamed.price_in, renamed.price_out) == ("OpenAI", 0.4, 1.6)
    assert (cleared.price_in, cleared.price_out) == (None, None)
    assert _code(registry.update, "openai", {"price_in": 1}) == "price_pair"
    assert _code(registry.update, "openai", {"label": ""}) == "label_invalid"
    assert _code(registry.update, "nope", {}) == "not_found"
    with pytest.raises(ValueError):
        registry.update("openai", {"kind": "ollama"})


def test_removing_a_provider_removes_its_key(tmp_path):
    registry = _registry(tmp_path)
    registry.add("vllm", "openai_compat", "http://localhost:8000/v1", key="sk-key-1234")

    registry.remove("vllm")

    assert registry.records() == []
    assert registry.key_source("vllm") is None
    assert "sk-key" not in (tmp_path / "data" / "secrets.json").read_text()
    assert _code(registry.remove, "vllm") == "not_found"


def test_damaged_files_count_as_empty_and_bad_records_are_skipped(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / "providers.json").write_text("{nope")
    assert _registry(tmp_path).records() == []

    good = {
        "id": "vllm",
        "kind": "openai_compat",
        "source": "user",
        "label": "v",
        "base_url": "http://localhost:8000/v1",
    }
    records = [
        {"id": "Bad Id", "kind": "ollama", "base_url": "http://localhost:1"},
        {"id": "x", "kind": "nope", "base_url": "http://localhost:1"},
        {"id": "y", "kind": "ollama", "base_url": "ftp://x"},
        "text",
        good,
        good,
    ]
    (data / "providers.json").write_text(json.dumps({"providers": records}))

    assert [r.id for r in _registry(tmp_path).records()] == ["vllm"]


def test_providers_can_be_added_from_several_threads(tmp_path):
    registry = _registry(tmp_path)

    def add(number):
        registry.add(
            f"p{number}", "openai_compat", f"http://localhost:{8000 + number}/v1"
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(add, range(16)))

    ids = sorted(r.id for r in _registry(tmp_path).records())
    assert ids == sorted(f"p{number}" for number in range(16))


# --- the environment --------------------------------------------------------


def test_the_environment_supplies_two_locked_providers(tmp_path):
    registry = _registry(tmp_path, ENV)

    local, llamacpp = registry.records()

    assert (local.id, local.kind, local.base_url, local.source, local.locked) == (
        "local",
        "ollama",
        "http://ollama:11434",
        "env",
        True,
    )
    assert (llamacpp.id, llamacpp.kind, llamacpp.base_url) == (
        "llamacpp",
        "llama_cpp",
        "http://llamacpp:8080",
    )
    assert _code(registry.remove, "local") == "locked"
    assert _code(registry.add, "local", "openai_compat", PUBLIC) == "id_taken"
    assert _code(registry.add, "other", "ollama", "http://localhost:1") == "kind_taken"


def test_an_environment_provider_follows_the_environment(tmp_path):
    _registry(tmp_path, {"OLLAMA_BASE_URL": "http://ollama:11434"})

    moved = _registry(tmp_path, {"OLLAMA_BASE_URL": "http://localhost:11434"})

    assert moved.get("local").base_url == "http://localhost:11434"
    assert _registry(tmp_path, {}).records() == []


def test_an_unusable_environment_value_is_reported_not_used(tmp_path):
    registry = _registry(
        tmp_path, {"OLLAMA_BASE_URL": "ftp://x", "LLAMACPP_BASE_URL": " "}
    )

    assert registry.records() == []
    assert registry.env_problems() == {
        "local": "Field 'OLLAMA_BASE_URL' must start with http:// or https://."
    }


def test_a_provider_of_the_environment_can_be_renamed_moved_and_given_a_lane(
    tmp_path,
):
    registry = _registry(tmp_path, ENV)

    registry.update("local", {"label": "My Ollama", "lane": "parallel"})
    moved = registry.update("local", {"base_url": "http://gpu-box:11434"})

    again = _registry(tmp_path, ENV)
    record = again.get("local")
    assert (record.label, record.lane) == ("My Ollama", "parallel")
    assert (record.base_url, record.url_saved) == ("http://gpu-box:11434", True)
    assert moved.confirmed_url is None
    # typed by the user, a single-label name is a host of the network
    with pytest.raises(ConfirmationRequired):
        again.client("local")


def test_dropping_the_saved_values_returns_a_provider_to_the_environment(tmp_path):
    registry = _registry(tmp_path, ENV)
    registry.update(
        "local",
        {"base_url": "http://gpu-box:11434", "label": "x", "lane": "parallel"},
    )

    back = registry.update("local", {"base_url": None, "label": None, "lane": None})

    assert (back.base_url, back.label, back.lane, back.url_saved) == (
        "http://ollama:11434",
        "local",
        None,
        False,
    )
    saved = json.loads((tmp_path / "data" / "providers.json").read_text())
    assert saved == {"providers": []}


def test_the_url_of_the_environment_typed_again_is_not_a_saved_one(tmp_path):
    registry = _registry(tmp_path, ENV)

    record = registry.update("local", {"base_url": "http://ollama:11434/"})

    assert (record.base_url, record.url_saved) == ("http://ollama:11434", False)
    assert registry.client("local").base_url == "http://ollama:11434"


def test_a_provider_of_the_environment_has_no_prices(tmp_path):
    registry = _registry(tmp_path, ENV)

    code = _code(registry.update, "local", {"price_in": 1, "price_out": 2})

    assert code == "locked_field"


def test_a_lane_is_chosen_by_the_user_and_checked(tmp_path):
    registry = _registry(tmp_path)

    record = registry.add(
        "vllm", "openai_compat", "http://localhost:8000/v1", lane="parallel"
    )

    assert record.lane == "parallel"
    assert _registry(tmp_path).get("vllm").lane == "parallel"
    assert registry.update("vllm", {"lane": None}).lane is None
    assert _code(registry.update, "vllm", {"lane": "fast"}) == "lane_invalid"
    assert (
        _code(registry.add, "x", "openai_compat", PUBLIC, lane="fast") == "lane_invalid"
    )


# --- the destination guard --------------------------------------------------


def test_a_public_url_gets_no_client_until_the_user_confirms_it(tmp_path):
    registry = _registry(tmp_path)
    registry.add("openai", "openai_compat", PUBLIC, key="sk-secret-1234")

    with pytest.raises(ConfirmationRequired) as error:
        registry.client("openai")
    assert (error.value.provider_id, error.value.url) == ("openai", PUBLIC)

    registry.confirm("openai")
    client = _registry(tmp_path).client("openai")

    assert isinstance(client, OpenAIClient)
    assert (client.base_url, client.api_key) == (PUBLIC, "sk-secret-1234")


def test_a_new_url_is_not_confirmed_and_does_not_keep_the_saved_key(tmp_path):
    registry = _registry(tmp_path)
    registry.add("openai", "openai_compat", PUBLIC, key="sk-secret-1234")
    registry.confirm("openai")

    registry.update("openai", {"label": "same url"})
    assert registry.client("openai").api_key == "sk-secret-1234"

    registry.update("openai", {"base_url": "https://other.example.com/v1"})
    with pytest.raises(ConfirmationRequired):
        registry.client("openai")
    assert registry.key_source("openai") is None
    registry.confirm("openai")
    assert registry.client("openai").api_key == ""


def test_this_machine_and_the_compose_network_need_no_confirmation(tmp_path):
    registry = _registry(tmp_path, ENV)
    registry.add("vllm", "openai_compat", "http://host.docker.internal:8000/v1")
    registry.add("lm", "openai_compat", "http://localhost:1234/v1")

    assert isinstance(registry.client("local"), OllamaClient)
    assert registry.client("local").base_url == "http://ollama:11434"
    assert registry.client("vllm").api_key == ""
    assert registry.client("lm").base_url == "http://localhost:1234/v1"
    assert registry.confirm("lm").confirmed_url is None


def test_another_machine_of_the_network_needs_a_confirmation(tmp_path):
    registry = _registry(tmp_path)
    registry.add("lan", "openai_compat", "http://192.168.1.5:8000/v1")

    with pytest.raises(ConfirmationRequired):
        registry.client("lan")


def test_the_confirmation_of_an_environment_provider_is_of_its_url(tmp_path):
    env = {"OLLAMA_BASE_URL": "https://ollama.example.com"}
    first = _registry(tmp_path, env)
    with pytest.raises(ConfirmationRequired):
        first.client("local")
    first.confirm("local")

    assert _registry(tmp_path, env).client("local").base_url == (
        "https://ollama.example.com"
    )
    moved = _registry(tmp_path, {"OLLAMA_BASE_URL": "https://other.example.com"})
    with pytest.raises(ConfirmationRequired):
        moved.client("local")


def test_every_kind_has_a_client(tmp_path):
    registry = _registry(tmp_path)
    for number, kind in enumerate(PROVIDER_KINDS):
        registry.add(f"p{number}", kind, "http://localhost:8000")

    assert [type(registry.client(r.id)) for r in registry.records()]


def test_the_llama_cpp_of_the_environment_gets_its_own_client(tmp_path):
    client = _registry(tmp_path, ENV).client("llamacpp")

    assert isinstance(client, LlamaCppProvider)
    assert client.base_url == "http://llamacpp:8080"


def test_an_unknown_provider_is_refused(tmp_path):
    assert _code(_registry(tmp_path, ENV).client, "nope") == "not_found"


# --- keys -------------------------------------------------------------------


def test_a_key_of_the_environment_wins_and_cannot_be_replaced(tmp_path):
    registry = _registry(tmp_path)
    registry.add(
        "vllm", "openai_compat", "http://localhost:8000/v1", key="sk-file-0000"
    )
    assert registry.client("vllm").api_key == "sk-file-0000"

    with_env = _registry(tmp_path, {"LMAO_SECRET_VLLM": "sk-env-1111"})

    assert with_env.client("vllm").api_key == "sk-env-1111"
    assert with_env.key_source("vllm") == "env"
    assert _code(with_env.update, "vllm", {}, key="sk-new-2222") == "key_from_env"
    # An environment key also blocks a key typed for a new provider.
    env = {"LMAO_SECRET_OTHER": "sk-env-3333"}
    other = _registry(tmp_path, env)
    assert (
        _code(other.add, "other", "openai_compat", PUBLIC, key="sk-new-3333")
        == "key_from_env"
    )
    assert all(r.id != "other" for r in other.records())


def test_a_key_of_the_environment_stays_when_the_url_changes(tmp_path):
    env = {"LMAO_SECRET_VLLM": "sk-env-1111"}
    registry = _registry(tmp_path, env)
    registry.add("vllm", "openai_compat", "http://localhost:8000/v1")

    registry.update("vllm", {"base_url": "http://localhost:9000/v1"})

    assert registry.client("vllm").api_key == "sk-env-1111"


def test_an_empty_key_keeps_the_saved_one(tmp_path):
    registry = _registry(tmp_path)
    registry.add("vllm", "openai_compat", "http://localhost:8000/v1", key="sk-key-1234")

    registry.update("vllm", {"label": "x"}, key="")

    assert registry.client("vllm").api_key == "sk-key-1234"
