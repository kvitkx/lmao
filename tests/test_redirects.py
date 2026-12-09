"""
Unit tests for the refusal of redirects. A 3xx is an error, never a success, and
the request is not sent again: the prompts go only where the user confirmed.
"""

from unittest.mock import MagicMock, patch

import pytest

from core.ollama_client import OllamaClient
from core.openai_client import OpenAIClient


def _redirect():
    response = MagicMock()
    response.status_code = 302
    response.ok = True
    response.headers = {"Location": "http://elsewhere.example/"}
    # `with` must yield this mock, as a real Response yields itself.
    response.__enter__.return_value = response
    return response


@pytest.mark.parametrize(
    "call, expected",
    [
        (lambda client: client.get_models(), []),
        (lambda client: client.get_model_sizes(), {}),
        (lambda client: client.get_loaded("m"), None),
        (lambda client: client.get_version(), None),
    ],
)
@patch("core.ollama_client.requests.get")
def test_ollama_reads_do_not_follow_a_redirect(mock_get, call, expected):
    mock_get.return_value = _redirect()

    assert call(OllamaClient("http://x:1")) == expected

    mock_get.assert_called_once()
    assert mock_get.call_args.kwargs["allow_redirects"] is False


@patch("core.ollama_client.requests.post")
def test_ollama_writes_do_not_follow_a_redirect(mock_post):
    mock_post.return_value = _redirect()
    client = OllamaClient("http://x:1")

    answered = client.generate("m", "hi")
    streamed = client.generate_stream("m", "hi")
    unloaded = client.unload("m")

    assert answered["success"] is False and "redirect" in answered["error"]
    assert streamed["success"] is False and "redirect" in streamed["error"]
    assert unloaded is False
    assert mock_post.call_count == 3
    for call in mock_post.call_args_list:
        assert call.kwargs["allow_redirects"] is False


@patch("core.openai_client.requests.get")
def test_openai_get_models_does_not_follow_a_redirect(mock_get):
    mock_get.return_value = _redirect()
    client = OpenAIClient("https://api.example.com/v1", "sk-secret-1234")

    assert client.get_models() == []

    assert client.last_error == "HTTP 302"
    assert mock_get.call_args.kwargs["allow_redirects"] is False


@patch("core.openai_client.requests.post")
def test_openai_calls_do_not_follow_a_redirect_or_send_again(mock_post):
    mock_post.return_value = _redirect()
    client = OpenAIClient("https://api.example.com/v1", "sk-secret-1234")

    answered = client.generate("m", "hi")
    streamed = client.generate_stream("m", "hi")

    assert answered["success"] is False and "redirect" in answered["error"]
    assert streamed["success"] is False and "redirect" in streamed["error"]
    assert mock_post.call_count == 2
    for call in mock_post.call_args_list:
        assert call.kwargs["allow_redirects"] is False
