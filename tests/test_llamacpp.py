"""
Unit tests for the llama.cpp router provider. Every HTTP call is mocked and the
replies are the captured fixtures, read for their structure only; a test that
makes a reply up says so.
"""

import json
import threading
from pathlib import Path

import pytest
import requests

from core.llamacpp_client import LOAD_POLL_SEC, LlamaCppProvider
from core.provider import Provider, cancelled_result

FIXTURES = Path(__file__).parent / "fixtures" / "llamacpp"
BASE = "http://llamacpp:8080"


def _read(name, ext="json"):
    return (FIXTURES / f"{name}.{ext}").read_text(encoding="utf-8")


MODEL = json.loads(_read("models-initial"))["data"][0]["id"]


class _Reply:
    """A reply: a body, a status and what a streamed reply needs."""

    def __init__(self, body, status=200):
        self.text = body if isinstance(body, str) else json.dumps(body)
        self.status_code = status
        self.ok = status < 400
        self.headers = {}
        self.closed = False

    @classmethod
    def fixture(cls, name, ext="json"):
        status = int(_read(name, "status").split()[0])
        return cls(_read(name, ext), status)

    def json(self):
        return json.loads(self.text)

    def raise_for_status(self):
        if not self.ok:
            raise requests.HTTPError(str(self.status_code), response=self)

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def iter_lines(self, **kwargs):
        yield from self.text.encode().split(b"\n")


class _Server:
    """Answers by method and path. A list is a sequence whose last reply repeats."""

    def __init__(self, routes):
        self.routes = {
            key: list(value) if isinstance(value, list) else [value]
            for key, value in routes.items()
        }
        self.calls = []

    def _answer(self, method, url, kwargs):
        path = url.removeprefix(BASE)
        self.calls.append((method, path, kwargs.get("json")))
        replies = self.routes[f"{method} {path}"]
        return replies.pop(0) if len(replies) > 1 else replies[0]

    def get(self, url, **kwargs):
        return self._answer("GET", url, kwargs)

    def post(self, url, **kwargs):
        return self._answer("POST", url, kwargs)


class _Clock:
    """Time that only the provider moves, by sleeping."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def serve(monkeypatch):
    def start(routes):
        server = _Server(routes)
        monkeypatch.setattr(requests, "get", server.get)
        monkeypatch.setattr(requests, "post", server.post)
        return server

    return start


@pytest.fixture
def clock(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr("core.llamacpp_client.time", clock)
    return clock


def _provider():
    return LlamaCppProvider(f"{BASE}/", "")


def _unloaded():
    return _Reply.fixture("models-initial")


def _loading():
    return _Reply.fixture("models-after-load-request")


def _loaded():
    return _Reply.fixture("models-loaded")


def _made_up(name, **changes):
    """A reply that was never captured: a fixture with fields changed."""
    body = json.loads(_read(name))
    for key, value in changes.items():
        if key == "state":
            body["data"][0]["status"]["value"] = value
        else:
            body[key] = value
    return _Reply(body)


def _paths(server):
    return [(method, path) for method, path, _ in server.calls]


def _chat_routes(reply, models):
    return {
        "GET /models": models,
        "POST /models/load": _Reply.fixture("models-load"),
        "POST /v1/chat/completions": reply,
    }


# --- the provider -----------------------------------------------------------


def test_it_is_a_provider_of_the_router_api():
    provider = LlamaCppProvider(f"{BASE}/", "sk-secret-1234")

    assert isinstance(provider, Provider)
    assert provider.runtime_name == "llama.cpp"
    assert provider.truncates_prompts is False
    assert provider.chat_url == f"{BASE}/v1/chat/completions"
    assert provider.get_loaded(MODEL) is None
    assert "sk-secret" not in repr(provider)


def test_the_models_are_the_ids_of_the_router_list(serve):
    server = serve({"GET /models": _unloaded()})

    assert _provider().get_models() == [MODEL]
    assert server.calls == [("GET", "/models", None)]


def test_the_request_turns_the_prompt_cache_off_and_sends_no_context_length():
    url, payload = _provider().build_request(
        "m", "hi", options={"temperature": 0, "num_ctx": 4096}
    )

    assert url == f"{BASE}/v1/chat/completions"
    assert payload["cache_prompt"] is False
    assert payload["temperature"] == 0
    assert "num_ctx" not in payload


# --- loading ----------------------------------------------------------------


def test_a_model_is_loaded_before_its_first_answer_and_the_wait_is_its_load_time(
    serve, clock
):
    server = serve(
        _chat_routes(
            _Reply.fixture("chat-completion"), [_unloaded(), _loading(), _loaded()]
        )
    )

    result = _provider().generate(MODEL, "hi")

    assert result["success"] is True
    assert result["response_text"]
    assert _paths(server) == [
        ("GET", "/models"),
        ("POST", "/models/load"),
        ("GET", "/models"),
        ("GET", "/models"),
        ("POST", "/v1/chat/completions"),
    ]
    assert server.calls[1][2] == {"model": MODEL}
    assert result["metrics"]["load_time_sec"] == LOAD_POLL_SEC
    assert result["metrics"]["total_time_sec"] >= LOAD_POLL_SEC
    chat = server.calls[-1][2]
    assert chat["model"] == MODEL
    assert chat["cache_prompt"] is False


def test_a_loaded_model_is_not_loaded_again(serve, clock):
    server = serve(_chat_routes(_Reply.fixture("chat-completion"), _loaded()))

    result = _provider().generate(MODEL, "hi")

    assert result["success"] is True
    assert result["metrics"]["load_time_sec"] == 0
    assert ("POST", "/models/load") not in _paths(server)


def test_a_model_that_is_loading_is_waited_for_without_a_second_request(serve, clock):
    server = serve(
        _chat_routes(_Reply.fixture("chat-completion"), [_loading(), _loaded()])
    )

    result = _provider().generate(MODEL, "hi")

    assert result["success"] is True
    assert ("POST", "/models/load") not in _paths(server)


def test_a_stream_loads_the_model_first_too(serve, clock):
    server = serve(
        _chat_routes(
            _Reply.fixture("chat-stream", "sse"), [_unloaded(), _loading(), _loaded()]
        )
    )
    pieces = []

    result = _provider().generate_stream(MODEL, "hi", on_token=pieces.append)

    assert result["success"] is True
    assert "".join(pieces) == result["response_text"]
    assert result["metrics"]["load_time_sec"] == LOAD_POLL_SEC
    assert server.calls[-1][2]["stream"] is True


def test_a_load_the_server_reports_as_failed_is_a_failed_call(serve, clock):
    # The failed state was never captured: this reply is made up.
    serve(
        {
            "GET /models": [_unloaded(), _made_up("models-initial", state="failed")],
            "POST /models/load": _Reply.fixture("models-load"),
        }
    )

    result = _provider().generate(MODEL, "hi")

    assert result == {
        "success": False,
        "error": "The server failed to load the model.",
    }


def test_a_model_that_never_loads_times_out(serve, clock):
    serve(
        {
            "GET /models": [_unloaded(), _loading()],
            "POST /models/load": _Reply.fixture("models-load"),
        }
    )

    result = _provider().generate(MODEL, "hi", timeout=2)

    assert result == {"success": False, "error": "The model is not loaded after 2 s."}


def test_a_model_the_router_does_not_have_is_a_failed_call(serve, clock):
    serve(
        {
            "GET /models": _unloaded(),
            "POST /models/load": _Reply.fixture("models-load-missing"),
        }
    )

    result = _provider().generate("does-not-exist", "hi")

    assert result == {"success": False, "error": "404: File Not Found"}


def test_a_stop_during_the_load_cancels_the_call(serve, clock):
    cancel = threading.Event()
    cancel.set()
    server = serve(
        {
            "GET /models": _unloaded(),
            "POST /models/load": _Reply.fixture("models-load"),
        }
    )

    result = _provider().generate_stream(MODEL, "hi", cancel=cancel)

    assert result == cancelled_result()
    assert ("POST", "/v1/chat/completions") not in _paths(server)


def test_a_redirect_of_the_router_is_refused(serve, clock):
    serve({"GET /models": _unloaded(), "POST /models/load": _Reply("", 302)})

    result = _provider().generate(MODEL, "hi")

    assert result["success"] is False
    assert "redirect" in result["error"]


# --- errors -----------------------------------------------------------------


def test_a_prompt_that_does_not_fit_the_window_is_an_overflow(serve):
    serve(_chat_routes(_Reply.fixture("chat-overflow"), _loaded()))

    result = _provider().generate(MODEL, "hi")

    assert result["success"] is False
    overflow = result["overflow"]
    assert overflow["prompt_tokens"] > overflow["context"] > 0


def test_the_other_rejections_are_plain_failures(serve):
    serve(_chat_routes(_Reply.fixture("chat-not-loaded"), _loaded()))

    result = _provider().generate(MODEL, "hi")

    assert result["success"] is False
    assert "overflow" not in result


# --- unloading --------------------------------------------------------------


def test_unload_asks_the_router_and_waits_until_the_model_is_gone(serve, clock):
    server = serve(
        {
            "GET /models": [_loaded(), _unloaded()],
            "POST /models/unload": _Reply.fixture("models-unload"),
        }
    )

    assert _provider().unload(MODEL) is True
    assert server.calls[1] == ("POST", "/models/unload", {"model": MODEL})


def test_a_model_that_is_not_loaded_is_not_asked_to_unload(serve, clock):
    server = serve({"GET /models": _unloaded()})

    assert _provider().unload(MODEL) is True
    assert server.calls == [("GET", "/models", None)]


def test_an_unload_that_fails_or_never_finishes_is_false(serve, clock):
    serve(
        {
            "GET /models": _loaded(),
            "POST /models/unload": _Reply({"error": {"message": "boom"}}, 500),
        }
    )
    assert _provider().unload(MODEL) is False

    serve(
        {
            "GET /models": _loaded(),
            "POST /models/unload": _Reply.fixture("models-unload"),
        }
    )
    assert _provider().unload(MODEL) is False


# --- what the server knows --------------------------------------------------


def test_sizes_are_known_only_for_loaded_models(serve):
    serve({"GET /models": [_unloaded(), _loaded()]})
    provider = _provider()

    assert provider.get_model_sizes() == {}
    sizes = provider.get_model_sizes()
    assert list(sizes) == [MODEL]
    assert sizes[MODEL] > 0


def test_the_version_is_the_build_of_the_server(serve):
    serve({"GET /props": _Reply.fixture("props-router")})
    build = json.loads(_read("props-router"))["build_info"]

    assert _provider().get_version() == build


def test_a_server_that_does_not_answer_has_no_version(serve):
    serve({"GET /props": _Reply({}, 500)})

    assert _provider().get_version() is None


def test_a_router_started_as_expected_has_no_warnings(serve):
    serve({"GET /props": _Reply.fixture("props-router")})

    assert _provider().warnings() == []


def test_a_router_that_loads_by_itself_or_keeps_several_models_is_warned_about(serve):
    # Made up: the capture was taken with the right arguments.
    props = json.loads(_read("props-router"))
    props.update(models_autoload=True, max_instances=3)
    serve({"GET /props": _Reply(props)})

    first, second = _provider().warnings()

    assert "--no-models-autoload" in first
    assert "--models-max 1" in second
