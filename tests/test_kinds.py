"""
Unit tests for the kinds of providers and the lane of a provider.
"""

import pytest

from core.kinds import EXCLUSIVE, PARALLEL, PROVIDER_KINDS, Placement, placement
from core.locality import THIS_HOST, locate


def test_every_kind_is_named_by_its_key():
    assert list(PROVIDER_KINDS) == ["ollama", "llama_cpp", "openai_compat"]
    assert all(kind.name == name for name, kind in PROVIDER_KINDS.items())


def test_capabilities_follow_what_each_server_offers():
    table = {
        name: (kind.can_list, kind.can_load, kind.can_unload, kind.can_meter)
        for name, kind in PROVIDER_KINDS.items()
    }

    assert table == {
        "ollama": (True, False, True, True),
        "llama_cpp": (True, True, True, False),
        "openai_compat": (True, False, False, False),
    }


@pytest.mark.parametrize(
    "kind, url, expected",
    [
        ("ollama", "http://localhost:11434", Placement(EXCLUSIVE, THIS_HOST)),
        ("ollama", "http://192.168.1.5:11434", Placement(EXCLUSIVE, "192.168.1.5")),
        (
            "llama_cpp",
            "http://host.docker.internal:8080",
            Placement(EXCLUSIVE, THIS_HOST),
        ),
        ("openai_compat", "http://localhost:8000/v1", Placement(EXCLUSIVE, THIS_HOST)),
        ("openai_compat", "http://10.0.0.5:8000/v1", Placement(EXCLUSIVE, "10.0.0.5")),
        ("openai_compat", "https://api.openai.com/v1", Placement(PARALLEL, None)),
    ],
)
def test_the_lane_follows_the_kind_and_the_address(kind, url, expected):
    assert placement(kind, locate(url)) == expected


def test_only_these_kinds_can_be_connected_once():
    single = [name for name, kind in PROVIDER_KINDS.items() if kind.single]

    assert single == ["ollama", "llama_cpp"]


def test_only_runtimes_that_serve_their_own_models_are_verified():
    verified = [name for name, kind in PROVIDER_KINDS.items() if kind.verify_models]

    assert verified == ["ollama", "llama_cpp"]


def test_a_lane_chosen_by_the_user_wins_over_the_kind_and_the_address():
    here = locate("http://localhost:11434")
    lan = locate("http://192.168.1.5:8000/v1")

    assert placement("ollama", here, lane=PARALLEL) == Placement(PARALLEL, None)
    assert placement("openai_compat", lan, lane=EXCLUSIVE) == Placement(
        EXCLUSIVE, "192.168.1.5"
    )
    # a cloud model has no hardware of this machine to share
    assert placement("ollama", here, "x:cloud", EXCLUSIVE) == Placement(PARALLEL, None)
