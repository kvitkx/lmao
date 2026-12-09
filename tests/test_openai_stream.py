"""
Unit tests for the streaming of the OpenAI-compatible client. Every HTTP call is
mocked. The captured llama.cpp streams are checked by structure only.
"""

import json
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from core.openai_client import INCOMPLETE_STREAM, OpenAIClient
from core.preflight import STATE_ERROR, _usage
from core.provider import cancelled_result

FIXTURES = Path(__file__).parent / "fixtures" / "llamacpp"


class _Sse:
    """A streaming reply: the lines of a server-sent events body."""

    def __init__(self, body, status=200, error=""):
        self.lines = body.encode().split(b"\n")
        self.status_code = status
        self.ok = status < 400
        self.text = error
        self._error = error
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        self.closed = True

    def json(self):
        return {"error": {"message": self._error}}

    def iter_lines(self, **kwargs):
        yield from self.lines


def _event(**fields):
    return f"data: {json.dumps(fields)}\n\n"


def _delta(text):
    choice = {"index": 0, "delta": {"content": text}, "finish_reason": None}
    return _event(choices=[choice])


STOP = _event(choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}])
USAGE = _event(choices=[], usage={"prompt_tokens": 7, "completion_tokens": 3})
DONE = "data: [DONE]\n\n"


def _client():
    return OpenAIClient("https://api.example.com/v1/", "sk-secret-1234")


def _stream(body, **kwargs):
    with patch("core.openai_client.requests.post", return_value=_Sse(body)) as post:
        result = _client().generate_stream("m", "hi", **kwargs)
    return result, post


def test_a_stream_reports_pieces_and_returns_the_usual_result():
    pieces = []

    result, post = _stream(
        _delta("Hel") + _delta("lo") + STOP + USAGE + DONE, on_token=pieces.append
    )

    assert pieces == ["Hel", "lo"]
    assert result["success"] is True
    assert result["response_text"] == "Hello"
    assert result["done_reason"] == "stop"
    assert result["prompt_eval_count"] == 7
    assert result["metrics"]["tokens_generated"] == 3
    assert result["metrics"]["tokens_per_second"] is None
    assert result["metrics"]["eval_time_sec"] is None
    sent = post.call_args.kwargs["json"]
    assert sent["stream"] is True
    assert sent["stream_options"] == {"include_usage": True}
    assert post.call_args.kwargs["stream"] is True
    assert post.call_args.kwargs["allow_redirects"] is False


def test_reasoning_content_never_reaches_the_text():
    reasoning = _event(
        choices=[
            {
                "index": 0,
                "delta": {"reasoning_content": "hmm", "content": "ok"},
                "finish_reason": None,
            }
        ]
    )

    result, _ = _stream(reasoning + STOP + DONE)

    assert result["response_text"] == "ok"


def test_comments_other_fields_and_split_data_lines_are_read_as_events():
    body = (
        ": keep-alive\n\n"
        "event: message\nid: 1\n"
        'data: {"choices": [{"index": 0,\n'
        'data: "delta": {"content": "ab"}, "finish_reason": null}]}\n\n'
    ) + STOP

    result, _ = _stream(body)

    assert result["response_text"] == "ab"


def test_a_stream_without_done_is_complete_when_it_has_a_finish_reason():
    result, _ = _stream(_delta("a") + STOP)

    assert result["success"] is True
    assert result["done_reason"] == "stop"


@pytest.mark.parametrize(
    "body",
    [
        _delta("a"),
        _delta("a") + 'data: {"choices": [{"delta": {"content": "b"}}]}',
        "",
    ],
)
def test_a_stream_with_neither_done_nor_a_finish_reason_is_a_failure(body):
    result, _ = _stream(body)

    assert result == {"success": False, "error": INCOMPLETE_STREAM}


def test_a_reply_without_usage_has_no_token_counts():
    result, _ = _stream(_delta("a") + STOP + DONE)

    assert result["prompt_eval_count"] is None
    assert result["metrics"]["tokens_generated"] is None
    assert result["metrics"]["total_time_sec"] >= 0


@pytest.mark.parametrize(
    "count, rate, expected",
    [(5, 80.456, 80.46), (1, 0.0, None), (5, 0.0, None), (None, 50.0, None)],
)
def test_the_decode_rate_comes_only_from_the_timings_of_the_server(
    count, rate, expected
):
    timings = _event(
        choices=[], timings={"predicted_n": count, "predicted_per_second": rate}
    )

    result, _ = _stream(_delta("a") + STOP + timings + DONE)

    assert result["metrics"]["tokens_per_second"] == expected


@patch("core.openai_client.requests.post")
def test_a_whole_reply_reads_the_same_fields(mock_post):
    reply = MagicMock()
    reply.status_code = 200
    reply.ok = True
    reply.json.return_value = {
        "choices": [{"message": {"content": "x"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 4, "completion_tokens": 2},
        "timings": {"predicted_n": 2, "predicted_per_second": 12.345},
    }
    mock_post.return_value = reply

    result = _client().generate("m", "hi")

    assert result["prompt_eval_count"] == 4
    assert result["metrics"]["tokens_generated"] == 2
    assert result["metrics"]["tokens_per_second"] == 12.35
    assert result["metrics"]["eval_time_sec"] is None


def test_a_rejected_stream_option_is_dropped_before_the_first_byte():
    bad = _Sse("", status=400, error="Unrecognized request argument: stream_options")
    good = _Sse(_delta("ok") + STOP + DONE)

    with patch("core.openai_client.requests.post", side_effect=[bad, good]) as post:
        result = _client().generate_stream("m", "hi")

    first, second = (call.kwargs["json"] for call in post.call_args_list)
    assert result["success"] is True
    assert "stream_options" in first
    assert "stream_options" not in second
    assert second["stream"] is True
    assert bad.closed is True


def test_an_error_status_is_a_failure_and_is_not_sent_again():
    bad = _Sse("", status=401, error="Incorrect API key provided")

    with patch("core.openai_client.requests.post", return_value=bad) as post:
        result = _client().generate_stream("m", "hi")

    assert result == {"success": False, "error": "401: Incorrect API key provided"}
    assert post.call_count == 1
    assert bad.closed is True


def test_an_error_event_in_the_stream_is_a_failure_without_the_key():
    body = _delta("a") + _event(error={"message": "Bad key sk-secret-1234 given"})

    result, _ = _stream(body)

    assert result == {"success": False, "error": "Bad key *** given"}


def test_a_cancelled_stream_closes_the_connection():
    cancel = threading.Event()
    reply = _Sse(_delta("a") + _delta("b") + STOP + DONE)

    with patch("core.openai_client.requests.post", return_value=reply):
        result = _client().generate_stream(
            "m", "hi", on_token=lambda _text: cancel.set(), cancel=cancel
        )

    assert result == cancelled_result()
    assert reply.closed is True


@patch("core.openai_client.time")
def test_a_stream_that_runs_past_its_time_fails(mock_time):
    mock_time.monotonic.side_effect = [0.0, 100.0]

    result, _ = _stream(_delta("a") + STOP + DONE, timeout=30)

    assert result == {"success": False, "error": "No complete answer within 30 s."}


def test_a_client_without_a_key_sends_no_authorization():
    client = OpenAIClient("http://localhost:8000/v1", "")

    with patch(
        "core.openai_client.requests.post", return_value=_Sse(_delta("a") + STOP)
    ) as post:
        client.generate_stream("m", "hi")

    assert post.call_args.kwargs["headers"] == {}


# --- the captured llama.cpp streams: structure only -------------------------


@pytest.mark.parametrize(
    "name, reason",
    [("chat-stream", "stop"), ("chat-stream-length", "length")],
)
def test_a_captured_stream_is_read_to_its_end(name, reason):
    body = (FIXTURES / f"{name}.sse").read_text(encoding="utf-8")
    pieces = []

    result, _ = _stream(body, on_token=pieces.append)

    assert result["success"] is True
    assert result["done_reason"] == reason
    assert result["response_text"]
    assert "".join(pieces) == result["response_text"]
    assert isinstance(result["metrics"]["tokens_generated"], int)
    rate = result["metrics"]["tokens_per_second"]
    assert rate is None or rate > 0


def test_a_one_token_capture_has_no_decode_rate():
    body = (FIXTURES / "chat-stream-length.sse").read_text(encoding="utf-8")

    result, _ = _stream(body)

    assert result["metrics"]["tokens_per_second"] is None


def test_a_captured_stream_that_was_dropped_is_incomplete():
    body = (FIXTURES / "chat-cancel.sse").read_text(encoding="utf-8")

    result, _ = _stream(body)

    assert result == {"success": False, "error": INCOMPLETE_STREAM}


def test_the_preflight_flags_a_reply_without_token_counts():
    reply = {"prompt_eval_count": None, "metrics": {"tokens_generated": None}}

    state, _ = _usage([reply])

    assert state == STATE_ERROR
