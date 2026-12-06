"""
Unit tests for the checks of a backend that will run candidates. The provider is a
scripted fake.
"""

from core.preflight import CANDIDATE_TOKENS, check_models, run_candidate_preflight
from core.provider import Provider


def ok(prompt_tokens=20, tokens=5):
    return {
        "success": True,
        "response_text": "ok",
        "done_reason": "stop",
        "prompt_eval_count": prompt_tokens,
        "metrics": {
            "total_time_sec": 0.1,
            "load_time_sec": 0,
            "eval_time_sec": 0.1,
            "tokens_generated": tokens,
            "tokens_per_second": 50,
        },
    }


def fail(error):
    return {"success": False, "error": error}


class FakeProvider(Provider):
    """Answers the plain call and the streamed call from a script."""

    def __init__(self, models=("m",), answer=None, stream=None, pieces=("o", "k")):
        self.models = list(models)
        self.answer = answer or ok()
        self.stream = stream or ok()
        self.pieces = pieces
        self.calls = []

    def get_models(self):
        return self.models

    def generate(
        self,
        model,
        prompt,
        system_prompt="",
        format=None,
        think=None,
        options=None,
        keep_alive=0,
        timeout=None,
    ):
        self.calls.append(("generate", model, options))
        return self.answer

    def generate_stream(
        self,
        model,
        prompt,
        system_prompt="",
        format=None,
        think=None,
        options=None,
        keep_alive=0,
        timeout=None,
        on_token=None,
        cancel=None,
    ):
        self.calls.append(("stream", model, options))
        if on_token is not None and self.stream["success"]:
            for piece in self.pieces:
                on_token(piece)
        return self.stream


def _states(report):
    return {check["key"]: check["state"] for check in report["checks"]}


def _check(report, key):
    return next(check for check in report["checks"] if check["key"] == key)


def test_a_working_backend_passes_every_check():
    provider = FakeProvider()

    report = run_candidate_preflight(provider, "m")

    assert report["ok"] is True
    assert [check["key"] for check in report["checks"]] == [
        "models",
        "generate",
        "stream",
        "usage",
    ]
    assert set(_states(report).values()) == {"done"}
    assert _check(report, "models")["detail"] == "1 listed"
    assert _check(report, "stream")["detail"] == "2 pieces"
    assert _check(report, "usage")["detail"] == "20 in · 5 out"
    options = {"num_predict": CANDIDATE_TOKENS}
    assert provider.calls == [("generate", "m", options), ("stream", "m", options)]


def test_a_backend_that_replies_at_once_still_passes_without_streaming():
    report = run_candidate_preflight(FakeProvider(pieces=("ok",)), "m")

    assert report["ok"] is True
    assert _check(report, "stream")["state"] == "done"
    assert _check(report, "stream")["detail"] == "one piece: no streaming"


def test_a_model_that_is_not_listed_skips_every_call():
    provider = FakeProvider(models=["other"])

    report = run_candidate_preflight(provider, "m")

    assert report["ok"] is False
    assert _states(report) == {
        "models": "error",
        "generate": "skipped",
        "stream": "skipped",
        "usage": "skipped",
    }
    assert provider.calls == []


def test_a_failed_answer_fails_the_check_but_the_stream_is_still_tried():
    report = run_candidate_preflight(FakeProvider(answer=fail("oom")), "m")

    assert report["ok"] is False
    assert _check(report, "generate")["detail"] == "oom"
    assert _states(report)["stream"] == "done"
    assert _states(report)["usage"] == "done"


def test_a_failed_stream_is_reported_but_does_not_fail_the_check():
    report = run_candidate_preflight(FakeProvider(stream=fail("boom")), "m")

    assert report["ok"] is True
    assert _check(report, "stream")["state"] == "error"
    assert _check(report, "stream")["detail"] == "boom"
    assert _states(report)["usage"] == "done"


def test_missing_token_usage_is_flagged_but_does_not_fail_the_check():
    provider = FakeProvider(answer=ok(tokens=0), stream=ok(tokens=0))

    report = run_candidate_preflight(provider, "m")

    assert report["ok"] is True
    assert _states(report)["usage"] == "error"


def test_the_model_list_alone_says_whether_a_backend_answers():
    good = check_models(FakeProvider(models=["a", "b"]))
    empty = FakeProvider(models=[])
    empty.last_error = "HTTP 404"
    bad = check_models(empty)

    assert good["ok"] is True
    assert good["checks"][0]["detail"] == "2 listed"
    assert bad["ok"] is False
    assert "HTTP 404" in bad["checks"][0]["detail"]
