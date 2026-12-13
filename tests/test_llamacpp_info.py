"""
Unit tests for what the llama.cpp router tells about a loaded model.
"""

import json
from pathlib import Path
from unittest.mock import patch

from core.llamacpp_client import LlamaCppProvider

FIXTURES = Path(__file__).parent / "fixtures" / "llamacpp"


def _info(listing, model):
    with patch.object(LlamaCppProvider, "_get", return_value=listing):
        return LlamaCppProvider("http://x:1", "").get_model_info(model)


def test_a_loaded_model_reports_its_quantization_size_and_window():
    listing = json.loads((FIXTURES / "models-loaded.json").read_text())

    info = _info(listing, listing["data"][0]["id"])

    assert set(info) == {"quantization", "size_bytes", "n_ctx"}
    assert isinstance(info["quantization"], str) and info["quantization"]
    assert info["size_bytes"] > 0
    assert info["n_ctx"] > 0


def test_a_model_that_is_not_loaded_has_no_info():
    listing = {"data": [{"id": "m", "status": {"value": "unloaded"}}]}

    assert _info(listing, "m") == {}
    assert _info(listing, "other") == {}
    assert _info({"data": []}, "m") == {}


def test_a_server_that_does_not_answer_has_no_info():
    with patch.object(LlamaCppProvider, "_get", side_effect=RuntimeError("down")):
        assert LlamaCppProvider("http://x:1", "").get_model_info("m") == {}
