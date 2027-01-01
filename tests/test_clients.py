"""
Unit tests for the providers of a run: what a payload may name, the guard and
the checks before a run starts. No Flask, no HTTP.
"""

from unittest.mock import patch

import pytest
from payloads import judged

from api.clients import (
    check_unchanged,
    describe_run,
    known_providers,
    leaves_machine,
    record_of,
    resolve_clients,
)
from api.errors import ApiError
from core.evaluator import judge_queues, run_mode
from core.form import build_project
from core.ollama_client import OllamaClient
from core.openai_client import OpenAIClient
from core.project import Provider
from core.registry import ConfirmationRequired, Registry

PUBLIC = "https://api.example.com/v1"
CLOUD = "gpt-oss:120b-cloud"


@pytest.fixture
def registry(tmp_path):
    registry = Registry(str(tmp_path / "data"), env={})
    registry.add("local", "ollama", "http://localhost:11434")
    registry.add("remote", "openai_compat", PUBLIC, key="sk-secret-1234")
    return registry


def _mode(judge, model, candidates):
    return run_mode(judge_queues({"judge": (judge, model)}, candidates))


def _project(registry, judge_provider="local", judge="j", candidates=("m",)):
    return build_project(
        judged(
            {
                "judge_provider": judge_provider,
                "judge": judge,
                "candidate_provider": "local",
                "candidates": list(candidates),
                "test_cases": [{"question": "Q?"}],
            }
        ),
        known_providers(registry),
    )


def test_the_connected_providers_become_project_records_without_a_key(registry):
    known = known_providers(registry)

    assert known["local"] == Provider("local", "ollama", "http://localhost:11434")
    assert known["remote"] == Provider("remote", "openai_compat", PUBLIC)


def test_a_provider_that_is_not_connected_is_a_client_error(registry):
    assert record_of(registry, "local").kind == "ollama"
    with pytest.raises(ApiError) as error:
        record_of(registry, "nope")

    assert (error.value.status, "nope" in error.value.message) == (400, True)


def test_the_clients_of_a_local_run_are_built_after_the_models_are_checked(registry):
    with patch.object(OllamaClient, "get_models", return_value=["j", "m"]):
        resolver = resolve_clients(registry, _project(registry))

    assert resolver.ids == ("local",)
    assert isinstance(resolver.get("local"), OllamaClient)


def test_a_model_that_is_not_installed_is_named_judge_first(registry):
    with patch.object(OllamaClient, "get_models", return_value=["x"]):
        with pytest.raises(ApiError) as error:
            resolve_clients(registry, _project(registry))

    assert error.value.message == "Models are not installed: j, m."
    assert error.value.status == 400


def test_a_destination_nobody_confirmed_gets_no_client_and_no_request(registry):
    project = _project(registry, "remote", "gpt")

    with patch.object(OpenAIClient, "get_models") as listed:
        with pytest.raises(ConfirmationRequired):
            resolve_clients(registry, project)
    listed.assert_not_called()

    registry.confirm("remote")
    with patch.object(OllamaClient, "get_models", return_value=["m"]):
        with patch.object(OpenAIClient, "get_models") as listed:
            resolver = resolve_clients(registry, project)

    listed.assert_not_called()  # the judge of an API is named by hand
    assert resolver.get("remote").api_key == "sk-secret-1234"


def test_a_cloud_model_needs_its_route_confirmed(registry):
    project = _project(registry, candidates=(CLOUD,))

    with pytest.raises(ConfirmationRequired) as error:
        resolve_clients(registry, project)

    assert error.value.what == "cloud"


def test_a_run_may_be_resumed_only_while_its_providers_are_as_they_were(registry):
    project = _project(registry, "remote", "gpt")
    check_unchanged(registry, project)

    registry.update("local", {"base_url": "http://localhost:11500"})
    with pytest.raises(ApiError) as moved:
        check_unchanged(registry, project)
    registry.update("local", {"base_url": "http://localhost:11434"})
    registry.remove("remote")
    with pytest.raises(ApiError) as gone:
        check_unchanged(registry, project)

    assert (moved.value.status, "points elsewhere" in moved.value.message) == (
        409,
        True,
    )
    assert (gone.value.status, "not connected" in gone.value.message) == (409, True)


def test_the_mode_follows_the_hardware_of_the_judge(registry):
    local = registry.get("local")
    remote = registry.get("remote")
    registry.add("lan", "openai_compat", "http://192.168.1.5:8000/v1")
    registry.add("box", "llama_cpp", "http://192.168.1.5:8080")
    lan, box = registry.get("lan"), registry.get("box")

    assert _mode(local, "j", [local]) == "local"  # the same hardware: one at a time
    assert _mode(local, CLOUD, [local]) == "cloud"  # a cloud model runs elsewhere
    assert _mode(remote, "gpt", [local]) == "cloud"  # an API
    assert _mode(lan, "gpt", [local]) == "cloud"  # another machine of the network
    assert _mode(lan, "gpt", [box]) == "local"  # the same machine of the network
    assert _mode(local, "j", [remote]) == "cloud"  # the candidates are at an API
    assert _mode(local, "j", [remote, local]) == "local"  # one of them is not


def test_a_lane_chosen_by_the_user_decides_the_mode(registry):
    registry.add("box", "llama_cpp", "http://192.168.1.5:8080")
    registry.add("lan", "openai_compat", "http://192.168.1.5:8000/v1")
    box = registry.get("box")

    assert _mode(registry.get("lan"), "gpt", [box]) == "local"
    registry.update("lan", {"lane": "parallel"})

    assert _mode(registry.get("lan"), "gpt", [box]) == "cloud"


def test_prompts_leave_the_machine_for_a_cloud_model_or_a_network_provider(registry):
    local = registry.get("local")

    assert leaves_machine(local, "j") is False
    assert leaves_machine(local, CLOUD) is True
    assert leaves_machine(registry.get("remote"), "gpt") is True


def test_a_run_is_described_by_its_mode_and_the_exposure_of_its_providers(registry):
    facts = describe_run(registry, _project(registry, "remote", "gpt"))

    assert facts.mode == "cloud"
    assert facts.exposures == {"local": "loopback", "remote": "network"}
    assert facts.notes == []


def test_a_provider_that_cannot_free_memory_is_noted_when_it_serves_several_models(
    registry,
):
    registry.add("vllm", "openai_compat", "http://localhost:8000/v1")
    known = known_providers(registry)

    def project(candidates):
        return build_project(
            judged(
                {
                    "judge_provider": "local",
                    "judge": "j",
                    "candidate_provider": "vllm",
                    "candidates": candidates,
                    "test_cases": [{"question": "Q?"}],
                }
            ),
            known,
        )

    one = describe_run(registry, project(["a"]))
    two = describe_run(registry, project(["a", "b"]))

    assert one.notes == []
    assert len(two.notes) == 1
    assert two.notes[0].startswith("vllm: ")
