"""
Unit tests for the evaluation pipeline.

The Ollama client is replaced by a scripted fake that also tracks which models
are loaded, so these tests exercise the real orchestration, retry and parsing
logic without any model. Every test runs in a temporary working directory (see
``conftest.py``), so the pipeline's relative ``history/`` folder is isolated.
"""

import dataclasses
import json
import re
import threading
from collections import Counter
from pathlib import Path

import pytest
from payloads import judged

from core.checkpoint import replay_events
from core.evaluator import EvaluationPipeline, JudgeQueue
from core.form import build_project
from core.judge import judge_kwargs
from core.project import HumanReview
from core.project import Provider as ProjectProvider
from core.prompts import (
    CATEGORIES,
    GRADE_SCHEMA,
    GRADER_SYSTEM,
    REFERENCE_SYSTEM,
    SUMMARY_SYSTEM,
    build_answer_prompt,
)
from core.provider import Provider, ProviderResolver, UnloadFailed
from core.scoring import thresholds
from core.settings import SCOPE_JUDGE, default_of
from core.snapshot import build_snapshot
from core.store import Store, run_path
from core.version import lmao_version

JUDGE_NUM_CTX = default_of(SCOPE_JUDGE, "context_length")
JUDGE_NUM_PREDICT = default_of(SCOPE_JUDGE, "max_output_tokens")
JUDGE_SEED = default_of(SCOPE_JUDGE, "seed")

TASK_ID = "run_test_20260101_000000"

PROVIDERS = {
    "local": ProjectProvider("local", "ollama", "http://localhost:11434"),
    "remote": ProjectProvider("remote", "openai_compat", "https://api.example.com/v1"),
}


def ok(
    text,
    tokens=100,
    eval_time=0.5,
    total=1.0,
    load=0.2,
    done="stop",
    prompt_tokens=100,
):
    """A successful OllamaClient.generate() result."""
    return {
        "success": True,
        "response_text": text,
        "done_reason": done,
        "prompt_eval_count": prompt_tokens,
        "metrics": {
            "total_time_sec": total,
            "load_time_sec": load,
            "eval_time_sec": eval_time,
            "tokens_generated": tokens,
            "tokens_per_second": tokens / eval_time,
        },
    }


def fail(error):
    """A failed OllamaClient.generate() result."""
    return {"success": False, "error": error}


def grade_json(score, comment="fine"):
    """A valid judge reply for a score; the category is derived from it."""
    category = next(c.id for c in CATEGORIES if c.low <= score <= c.high)
    return json.dumps({"comment": comment, "category": category, "score": score})


class FakeOllama:
    """Scripted, thread-safe stand-in for OllamaClient that tracks loaded models.

    Calls are routed by their system prompt and format: reference calls consume
    ``references``, calls with the grade schema consume ``grades`` in order, the
    summary call returns ``summary`` and everything else is a candidate call.
    A scripted value may be an exception, which is raised. Candidates listed in
    ``wait_for_grading`` block until some grading call has happened, which
    proves that grading runs while candidates are still generating.
    """

    truncates_prompts = True

    def __init__(
        self,
        answers=None,
        grades=None,
        references=None,
        summary=None,
        wait_for_grading=(),
        sizes=None,
        memory=None,
        info=None,
        notes=None,
    ):
        self.answers = answers or {}
        self.grades = list(grades or [])
        self.references = list(references or [])
        self.summary = summary or ok("## Summary")
        self.wait_for_grading = set(wait_for_grading)
        self.reference_calls = []
        self.grading_calls = []
        self.summary_calls = []
        self.candidate_calls = []
        self.loaded = set()
        self.loads = {}
        self.unloaded = []
        self.max_loaded = 0
        self.sizes = sizes or {}
        self.memory = memory or {}
        self.info = info or {}
        self.notes = notes or []
        self.footprint_calls = []
        self.graded = threading.Event()
        self.stream_tokens = False
        self._lock = threading.Lock()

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
        call = {
            "model": model,
            "prompt": prompt,
            "system_prompt": system_prompt,
            "think": think,
            "options": options,
        }
        with self._lock:
            if model not in self.loaded:
                self.loads[model] = self.loads.get(model, 0) + 1
                self.loaded.add(model)
            self.max_loaded = max(self.max_loaded, len(self.loaded))

            if system_prompt == REFERENCE_SYSTEM:
                self.reference_calls.append(call)
                return self._next(self.references, ok("reference answer"))
            if system_prompt == SUMMARY_SYSTEM:
                self.summary_calls.append(call)
                return self.summary
            if format == GRADE_SCHEMA:
                self.grading_calls.append(call)
                self.graded.set()
                return self._next(self.grades, ok(grade_json(80)))

            self.candidate_calls.append(call)
            scripted = self.answers.get(model, ok("answer"))

        if model in self.wait_for_grading:
            assert self.graded.wait(timeout=5), "grading did not run in parallel"
        if isinstance(scripted, Exception):
            raise scripted
        return scripted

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
        result = self.generate(
            model,
            prompt,
            system_prompt=system_prompt,
            format=format,
            think=think,
            options=options,
            keep_alive=keep_alive,
            timeout=timeout,
        )
        if self.stream_tokens and on_token and result["success"]:
            for piece in re.findall(r"\S+\s*", result["response_text"]):
                on_token(piece)
        return result

    def unload(self, model):
        with self._lock:
            self.loaded.discard(model)
            self.unloaded.append(model)
        return True

    def get_model_sizes(self):
        return dict(self.sizes)

    def get_loaded(self, model):
        self.footprint_calls.append(model)
        return self.memory.get(model)

    def get_model_info(self, model):
        return dict(self.info.get(model, {}))

    def warnings(self):
        return list(self.notes)

    def get_version(self):
        return "0.0.0-test"

    @staticmethod
    def _next(queue, default):
        item = queue.pop(0) if queue else default
        if isinstance(item, Exception):
            raise item
        return item


class Pipeline(EvaluationPipeline):
    """The pipeline bound to a candidate provider, as most tests build it.

    The judge is the same provider unless a test gives another one. The real
    signature (a project and a Providers pair) is used directly in the test of
    the two providers below. Tests give the payload of the web UI.
    """

    def __init__(self, candidate):
        super().__init__(durable=False)
        self.candidate = candidate

    def _resolver(self, project, judge):
        judge_client = judge or self.candidate
        clients = {
            p.id: (self.candidate if p.id == "local" else judge_client)
            for p in project.providers
        }
        if project.judges[0].provider == "local" and judge is not None:
            clients["local"] = judge
        return ProviderResolver(clients)

    def run_evaluation(
        self, task_id, payload, update_status_cb, judge=None, cancel=None
    ):
        project = build_project(payload, PROVIDERS)
        super().run_evaluation(
            task_id,
            project,
            update_status_cb,
            self._resolver(project, judge),
            cancel=cancel,
            mode="local" if project.judges[0].provider == "local" else "cloud",
        )

    def resume_evaluation(self, task_id, update_status_cb, judge=None, cancel=None):
        store = Store.open(run_path(self.history_dir, task_id), durable=self.durable)
        try:
            project = store.project
        finally:
            store.close()
        super().resume_evaluation(
            task_id,
            update_status_cb,
            self._resolver(project, judge),
            cancel=cancel,
        )


def make_payload(**overrides):
    payload = {
        "judge_provider": "local",
        "candidate_provider": "local",
        "candidates": ["cand-a", "cand-b"],
        "judge": "judge",
        "base_rationale": "Be strict.",
        "test_cases": [
            {
                "tag": "logic",
                "question": "What is 2+2?",
                "specific_rationale": "Must say 4.",
            }
        ],
    }
    payload.update(overrides)
    return judged(payload)


def run(pipeline, payload=None, judge_provider=None, task_id=TASK_ID):
    """Runs the pipeline and returns the emitted events."""
    events = []
    pipeline.run_evaluation(
        task_id,
        payload if payload is not None else make_payload(),
        lambda task_id, event: events.append(event),
        judge_provider,
    )
    return events


def saved(pipeline, task_id=TASK_ID):
    """The snapshot of a saved run, as the results API shows it."""
    store = Store.open(run_path(pipeline.history_dir, task_id), readonly=True)
    try:
        return build_snapshot(store)
    finally:
        store.close()


def finished_steps(pipeline, task_id=TASK_ID):
    store = Store.open(run_path(pipeline.history_dir, task_id), readonly=True)
    try:
        return store.finished_steps()
    finally:
        store.close()


def load(pipeline, name):
    data = saved(pipeline)
    if name == "technical_metrics.json":
        return {
            "judge_model": data["judge_model"],
            "mode": data["mode"],
            "metrics": data["metrics"],
        }
    return data


def stable(questions, *drop):
    """The entries without the ids and fields that differ between two runs."""
    drop = ("answer_id", *drop)
    return [
        {
            **question,
            "results": [
                {k: v for k, v in entry.items() if k not in drop}
                for entry in question["results"]
            ],
        }
        for question in questions
    ]


def results_by_model(pipeline, question=0):
    questions = load(pipeline, "evaluation_results.json")["questions_results"]
    return {r["model_name"]: r for r in questions[question]["results"]}


def summary_by_model(pipeline):
    summary = load(pipeline, "evaluation_results.json")["summary"]
    return {m["model"]: m for m in summary["models"]}


def two_questions(**overrides):
    test_cases = [{"question": "Q1"}, {"question": "Q2"}]
    return make_payload(test_cases=test_cases, **overrides)


# --- happy path -------------------------------------------------------------


def test_full_run_emits_events_and_saves_results():
    ollama = FakeOllama(grades=[ok(grade_json(90)), ok(grade_json(40))])
    pipeline = Pipeline(ollama)

    events = run(pipeline)

    assert [event["type"] for event in events] == [
        "reference_start",
        "reference_done",
        "candidate_start",
        "answer_start",
        "answer_done",
        "candidate_start",
        "answer_start",
        "answer_done",
        "grading_start",
        "grading_done",
        "grading_start",
        "grading_done",
        "summary_start",
        "summary_done",
        "completed",
    ]
    assert events[4] == {
        "type": "answer_done",
        "phase": "answer",
        "model": "cand-a",
        "question": "q1",
        "progress": {"done": 2, "total": 6},
        "success": True,
        "error": None,
    }
    assert events[-2]["progress"] == {"done": 6, "total": 6}

    results = load(pipeline, "evaluation_results.json")
    assert results["schema_version"] == 9
    assert "finished_steps" not in results
    assert results["thresholds"] == thresholds()
    assert results["task_id"] == TASK_ID
    assert results["judge_model"] == "judge"
    assert results["mode"] == "local"
    assert results["judge_provider"] == "local"
    assert results["judge_is_candidate"] is False
    assert results["status"] == "completed"
    assert results["finished_at"] is not None

    [question] = results["questions_results"]
    assert question["id"] == "q1"
    assert question["tag"] == "logic"
    assert question["specific_rationale"] == "Must say 4."
    assert question["reference"] == {"text": "reference answer", "source": "generated"}
    assert question["no_reference"] is False
    expected = {
        "model_name": "cand-a",
        "provider": "local",
        "answer": "answer",
        "status": "ok",
        "category": "perfect",
        "score": 90,
        "comment": "fine",
        "truncated": False,
        "done_reason": "stop",
        "error": None,
        "tps": 200.0,
        "cps": 12.0,
        "time_sec": 0.8,
        "tokens": 100,
        "chars": 6,
        "load_time_sec": 0.2,
        "eval_time_sec": 0.5,
        "total_time_sec": 1.0,
        "judge_provider": "local",
        "judge_model": "judge",
    }
    first = question["results"][0]
    assert {key: first[key] for key in expected} == expected
    assert first["answer_id"]
    assert question["results"][1]["category"] == "instruction_violation"

    summary = results["summary"]
    assert summary["text"] == "## Summary"
    assert summary["recommendation"] == {
        "model": "cand-a",
        "rule": "fastest_above_threshold",
        "confidence": "low",
    }
    stats = summary_by_model(pipeline)
    assert (stats["cand-a"]["median"], stats["cand-a"]["pass_rate"]) == (90, 1.0)
    assert (stats["cand-b"]["median"], stats["cand-b"]["fails"]) == (40, 1)
    assert (stats["cand-a"]["mean"], stats["cand-b"]["mean"]) == (90, 40)


def test_questions_get_ids_and_default_tags_and_metrics_accumulate():
    pipeline = Pipeline(FakeOllama())
    test_cases = [{"question": "Q1"}, {"question": "Q2", "tag": "custom"}]

    run(pipeline, make_payload(test_cases=test_cases))

    questions = load(pipeline, "evaluation_results.json")["questions_results"]
    assert [(q["id"], q["tag"]) for q in questions] == [("q1", "Q1"), ("q2", "custom")]

    technical = load(pipeline, "technical_metrics.json")
    assert technical["judge_model"] == "judge"
    assert technical["mode"] == "local"
    assert technical["metrics"]["cand-a"] == {
        "total_time_sec": 2.0,
        "load_time_sec": 0.4,
        "eval_time_sec": 1.0,
        "tokens_generated": 200,
        "tokens_per_second": 200.0,
    }


def test_candidates_get_a_length_limited_prompt_without_thinking():
    ollama = FakeOllama()

    run(Pipeline(ollama))

    for call in ollama.candidate_calls:
        assert call["prompt"] == build_answer_prompt("What is 2+2?")
        assert call["think"] is False
        assert call["options"] == {"num_predict": 1000}


def test_chars_per_second_counts_the_cleaned_answer():
    ollama = FakeOllama(
        answers={"cand-a": ok("<think>hmm</think>\nfinal answer", eval_time=0.5)}
    )
    pipeline = Pipeline(ollama)

    run(pipeline)

    assert results_by_model(pipeline)["cand-a"]["cps"] == 24.0
    assert summary_by_model(pipeline)["cand-a"]["median_cps"] == 24.0


# --- model loading ----------------------------------------------------------


def test_models_are_loaded_once_and_never_together():
    ollama = FakeOllama()

    run(Pipeline(ollama), two_questions())

    # The judge is loaded twice: for the references, then for grading and summary.
    assert ollama.loads == {"judge": 2, "cand-a": 1, "cand-b": 1}
    assert ollama.max_loaded == 1
    assert ollama.loaded == set()


def test_local_mode_grades_model_by_model():
    ollama = FakeOllama()

    events = run(Pipeline(ollama), two_questions())

    graded = [
        (e["model"], e["question"]) for e in events if e["type"] == "grading_start"
    ]
    assert graded == [
        ("cand-a", "q1"),
        ("cand-a", "q2"),
        ("cand-b", "q1"),
        ("cand-b", "q2"),
    ]


def test_models_are_unloaded_when_a_call_raises():
    ollama = FakeOllama(answers={"cand-a": RuntimeError("boom")})

    with pytest.raises(RuntimeError):
        run(Pipeline(ollama))

    assert ollama.loaded == set()


def test_duplicate_candidates_are_run_once():
    ollama = FakeOllama()

    run(Pipeline(ollama), make_payload(candidates=["cand-a", "cand-a"]))

    assert ollama.loads["cand-a"] == 1
    assert len(ollama.candidate_calls) == 1


def test_judge_is_candidate_flag():
    pipeline = Pipeline(FakeOllama())

    run(pipeline, make_payload(candidates=["judge", "cand-a"]))

    results = load(pipeline, "evaluation_results.json")
    assert results["judge_is_candidate"] is True


# --- blind grading ----------------------------------------------------------


def test_judge_prompts_never_contain_model_names():
    ollama = FakeOllama()

    run(Pipeline(ollama))

    assert len(ollama.grading_calls) == 2
    for call in ollama.grading_calls:
        assert "cand-a" not in call["prompt"] + call["system_prompt"]
        assert "cand-b" not in call["prompt"] + call["system_prompt"]


def test_think_blocks_are_hidden_from_judge():
    ollama = FakeOllama(answers={"cand-a": ok("<think>hmm</think>\nfinal answer")})
    pipeline = Pipeline(ollama)

    run(pipeline)

    prompt = ollama.grading_calls[0]["prompt"]
    assert "final answer" in prompt
    assert "hmm" not in prompt
    assert results_by_model(pipeline)["cand-a"]["answer"] == "final answer"


def test_truncated_answers_are_flagged_and_cannot_pass():
    ollama = FakeOllama(
        answers={
            "cand-a": ok("partial", done="length"),
            "cand-b": ok("<think>never closed"),
        },
        grades=[ok(grade_json(95)), ok(grade_json(95))],
    )
    pipeline = Pipeline(ollama)

    run(pipeline)

    results = results_by_model(pipeline)
    assert results["cand-a"]["status"] == "truncated"
    assert results["cand-a"]["done_reason"] == "length"
    assert results["cand-b"]["status"] == "truncated"
    assert results["cand-b"]["truncated"] is True
    assert results["cand-a"]["score"] == 95
    assert all("cut off" in call["prompt"] for call in ollama.grading_calls)
    stats = summary_by_model(pipeline)
    assert stats["cand-a"]["pass_rate"] == 0.0
    assert stats["cand-b"]["pass_rate"] == 0.0


# --- failures ---------------------------------------------------------------


def test_generation_error_is_recorded_and_not_graded():
    ollama = FakeOllama(answers={"cand-b": fail("oom")})
    pipeline = Pipeline(ollama)

    events = run(pipeline)

    failed = [e for e in events if e["type"] == "answer_done" and not e["success"]]
    assert [(e["model"], e["error"]) for e in failed] == [("cand-b", "oom")]
    cand_b = results_by_model(pipeline)["cand-b"]
    assert cand_b["status"] == "generation_error"
    assert cand_b["answer"] == ""
    assert cand_b["error"] == "oom"
    assert cand_b["score"] is None
    assert len(ollama.grading_calls) == 1
    stats = summary_by_model(pipeline)["cand-b"]
    assert (stats["n"], stats["median"], stats["errors"]) == (1, 0, 1)
    assert events[-2]["progress"] == {"done": 6, "total": 6}
    assert events[-1]["type"] == "completed"


def test_judge_is_retried_with_new_seed_and_error_hint():
    ollama = FakeOllama(
        grades=[ok("not json"), ok(grade_json(90)), ok(grade_json(40))],
    )
    pipeline = Pipeline(ollama)

    run(pipeline)

    calls = ollama.grading_calls
    assert [c["options"]["seed"] for c in calls] == [
        JUDGE_SEED,
        JUDGE_SEED + 1,
        JUDGE_SEED,
    ]
    assert calls[0]["system_prompt"] == GRADER_SYSTEM
    assert "rejected" in calls[1]["system_prompt"]
    assert "rejected" not in calls[2]["system_prompt"]
    assert all(c["options"]["temperature"] == 0 for c in calls)
    assert results_by_model(pipeline)["cand-a"]["score"] == 90


def test_judge_gives_up_after_three_invalid_replies():
    ollama = FakeOllama(grades=[ok("not json")] * 3 + [ok(grade_json(40))])
    pipeline = Pipeline(ollama)

    events = run(pipeline)

    graded = [e for e in events if e["type"] == "grading_done"]
    assert graded[0]["success"] is False
    assert graded[0]["error"].startswith("Invalid JSON")
    assert graded[1]["success"] is True
    cand_a = results_by_model(pipeline)["cand-a"]
    assert cand_a["status"] == "judge_error"
    assert cand_a["score"] is None
    assert cand_a["answer"] == "answer"
    stats = summary_by_model(pipeline)["cand-a"]
    assert (stats["n"], stats["median"], stats["judge_errors"]) == (0, None, 1)
    assert events[-1]["type"] == "completed"


def test_score_outside_the_category_is_rejected():
    bad = ok('{"comment": "c", "category": "perfect", "score": 10}')
    pipeline = Pipeline(FakeOllama(grades=[bad] * 3))

    run(pipeline)

    assert "outside 'perfect'" in results_by_model(pipeline)["cand-a"]["error"]


def test_judge_call_failure_is_reported():
    ollama = FakeOllama(grades=[fail("timeout")] * 3)
    pipeline = Pipeline(ollama)

    events = run(pipeline)

    graded = next(e for e in events if e["type"] == "grading_done")
    assert (graded["success"], graded["error"]) == (False, "timeout")
    assert len(ollama.grading_calls) == 4


def test_prompt_that_overflows_the_context_is_not_retried():
    ollama = FakeOllama(
        grades=[ok(grade_json(90), prompt_tokens=JUDGE_NUM_CTX), ok(grade_json(40))]
    )
    pipeline = Pipeline(ollama)

    run(pipeline)

    assert len(ollama.grading_calls) == 2
    cand_a = results_by_model(pipeline)["cand-a"]
    assert cand_a["status"] == "judge_error"
    assert "context window" in cand_a["error"]


# --- references -------------------------------------------------------------


def test_generated_reference_is_made_once_and_given_to_the_judge():
    ollama = FakeOllama()

    run(Pipeline(ollama))

    [call] = ollama.reference_calls
    assert call["model"] == "judge"
    assert call["think"] is False
    assert call["options"]["temperature"] == 0
    for grading in ollama.grading_calls:
        assert (
            "<reference_answer>\nreference answer\n</reference_answer>"
            in (grading["prompt"])
        )


def test_provided_reference_overrides_generation():
    ollama = FakeOllama()
    pipeline = Pipeline(ollama)
    test_cases = [{"question": "What is 2+2?", "reference": " Four. "}]

    events = run(pipeline, make_payload(test_cases=test_cases))

    assert ollama.reference_calls == []
    [question] = load(pipeline, "evaluation_results.json")["questions_results"]
    assert question["reference"] == {"text": "Four.", "source": "provided"}
    assert question["no_reference"] is False
    done = next(e for e in events if e["type"] == "reference_done")
    assert (done["success"], done["source"]) == (True, "provided")
    assert (
        "<reference_answer>\nFour.\n</reference_answer>"
        in (ollama.grading_calls[0]["prompt"])
    )


def test_reference_generation_is_retried_once():
    ollama = FakeOllama(references=[fail("x"), ok("second try")])
    pipeline = Pipeline(ollama)

    run(pipeline)

    assert [c["options"]["seed"] for c in ollama.reference_calls] == [
        JUDGE_SEED,
        JUDGE_SEED + 1,
    ]
    [question] = load(pipeline, "evaluation_results.json")["questions_results"]
    assert question["reference"] == {"text": "second try", "source": "generated"}


def test_unusable_reference_is_flagged_and_excluded_from_the_score():
    ollama = FakeOllama(references=[ok("cut", done="length"), ok("   ")])
    pipeline = Pipeline(ollama)

    events = run(pipeline)

    done = next(e for e in events if e["type"] == "reference_done")
    assert (done["success"], done["source"]) == (False, "none")
    [question] = load(pipeline, "evaluation_results.json")["questions_results"]
    assert question["reference"] == {"text": None, "source": "none"}
    assert question["no_reference"] is True
    assert all(
        "No reference answer is available" in call["prompt"]
        for call in ollama.grading_calls
    )
    stats = summary_by_model(pipeline)["cand-a"]
    assert (stats["n"], stats["n_no_reference"]) == (0, 1)
    recommendation = load(pipeline, "evaluation_results.json")["summary"][
        "recommendation"
    ]
    assert recommendation["model"] is None


# --- summary ----------------------------------------------------------------


def test_summary_prompt_receives_python_aggregates():
    ollama = FakeOllama()

    run(Pipeline(ollama))

    [call] = ollama.summary_calls
    assert '"cand-a": graded=1, mean=80.0, median=80' in call["prompt"]
    assert 'Recommended model: "cand-a"' in call["prompt"]


def test_failed_summary_is_stored_as_message():
    ollama = FakeOllama(summary=fail("boom"))
    pipeline = Pipeline(ollama)

    events = run(pipeline)

    summary_done = next(e for e in events if e["type"] == "summary_done")
    assert summary_done["success"] is False
    assert events[-1]["type"] == "completed"
    summary = load(pipeline, "evaluation_results.json")["summary"]
    assert summary["text"] == "Failed to generate summary: boom"


# --- cloud mode -------------------------------------------------------------


def test_cloud_mode_gives_the_same_results_as_local_mode():
    local = Pipeline(FakeOllama())
    run(local, two_questions())
    local_results = saved(local)

    cloud = Pipeline(FakeOllama())
    cloud_id = "run_cloud_20260101_000000"
    run(cloud, two_questions(judge_provider="remote"), task_id=cloud_id)
    cloud_results = saved(cloud, cloud_id)

    assert (local_results["mode"], cloud_results["mode"]) == ("local", "cloud")
    drop = ("judge_provider", "judgments")
    assert stable(cloud_results["questions_results"], *drop) == stable(
        local_results["questions_results"], *drop
    )
    assert cloud_results["summary"] == local_results["summary"]
    assert cloud_results["metrics"] == local_results["metrics"]


def test_cloud_mode_grades_while_candidates_are_still_generating():
    ollama = FakeOllama(wait_for_grading={"cand-b"})

    events = run(Pipeline(ollama), make_payload(judge_provider="remote"))

    assert events[-1]["type"] == "completed"


def test_cloud_mode_only_unloads_local_candidates():
    ollama = FakeOllama()

    run(Pipeline(ollama), make_payload(judge_provider="remote"))

    assert ollama.unloaded == ["cand-a", "cand-b"]
    assert ollama.loads["cand-a"] == 1
    assert ollama.loads["cand-b"] == 1


def test_cloud_mode_reports_the_same_events_with_ordered_progress():
    local_events = run(Pipeline(FakeOllama()), two_questions())

    events = run(
        Pipeline(FakeOllama()),
        two_questions(judge_provider="remote"),
        task_id="run_cloud_20260101_000000",
    )

    assert Counter(e["type"] for e in events) == Counter(
        e["type"] for e in local_events
    )
    progress = [e["progress"]["done"] for e in events if "progress" in e]
    assert progress == sorted(progress)
    assert events[-2]["progress"] == {"done": 11, "total": 11}
    for question in ("q1", "q2"):
        reference_done = next(
            i
            for i, e in enumerate(events)
            if e["type"] == "reference_done" and e["question"] == question
        )
        first_grading = next(
            i
            for i, e in enumerate(events)
            if e["type"] == "grading_start" and e["question"] == question
        )
        assert reference_done < first_grading


def test_cloud_mode_reraises_worker_errors():
    ollama = FakeOllama(references=[RuntimeError("boom")])

    with pytest.raises(RuntimeError, match="boom"):
        run(Pipeline(ollama), make_payload(judge_provider="remote"))

    assert "cand-a" not in ollama.loaded


def test_cloud_mode_reports_grading_failures():
    ollama = FakeOllama(grades=[fail("timeout")] * 3)
    pipeline = Pipeline(ollama)

    run(pipeline, make_payload(candidates=["cand-a"], judge_provider="remote"))

    cand_a = results_by_model(pipeline)["cand-a"]
    assert (cand_a["status"], cand_a["error"]) == ("judge_error", "timeout")


# --- tokens, length and memory ----------------------------------------------


def test_answers_record_tokens_and_characters():
    ollama = FakeOllama(answers={"cand-a": ok("hello", tokens=40)})
    pipeline = Pipeline(ollama)

    run(pipeline)

    entry = results_by_model(pipeline)["cand-a"]
    assert (entry["tokens"], entry["chars"]) == (40, 5)
    assert summary_by_model(pipeline)["cand-a"]["avg_chars"] == 5


def test_footprint_is_read_once_per_model_and_saved_in_the_summary():
    ollama = FakeOllama(
        sizes={"cand-a": 2_000_000_000},
        memory={"cand-a": {"size": 3_000_000_000, "size_vram": 2_500_000_000}},
    )
    pipeline = Pipeline(ollama)

    run(pipeline, two_questions())

    assert ollama.footprint_calls == ["cand-a", "cand-b"]
    stats = summary_by_model(pipeline)
    assert stats["cand-a"]["size_bytes"] == 2_000_000_000
    assert stats["cand-a"]["memory_bytes"] == 3_000_000_000
    assert stats["cand-a"]["vram_bytes"] == 2_500_000_000
    assert stats["cand-b"]["size_bytes"] is None
    assert stats["cand-b"]["memory_bytes"] is None
    assert stats["cand-b"]["score_per_gb"] is None


def test_footprint_is_not_read_after_a_failed_answer():
    ollama = FakeOllama(answers={"cand-a": fail("oom")})
    pipeline = Pipeline(ollama)

    run(pipeline)

    assert ollama.footprint_calls == ["cand-b"]
    assert summary_by_model(pipeline)["cand-a"]["memory_bytes"] is None


def test_cloud_mode_saves_the_footprint_of_local_candidates():
    ollama = FakeOllama(
        sizes={"cand-a": 1_000_000_000},
        memory={"cand-a": {"size": 2, "size_vram": 1}},
    )
    pipeline = Pipeline(ollama)

    run(pipeline, make_payload(judge_provider="remote"))

    stats = summary_by_model(pipeline)["cand-a"]
    assert (stats["size_bytes"], stats["memory_bytes"], stats["vram_bytes"]) == (
        1_000_000_000,
        2,
        1,
    )


# --- providers --------------------------------------------------------------


class _RemoteOnly(Provider):
    """Implements only what every provider must: no unload, sizes or memory."""

    def __init__(self):
        self.fake = FakeOllama()

    def get_models(self):
        return ["judge", "cand-a", "cand-b"]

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
        return self.fake.generate(
            model, prompt, system_prompt, format, think, options, keep_alive, timeout
        )


def test_pipeline_runs_with_a_provider_without_local_capabilities():
    pipeline = Pipeline(_RemoteOnly())

    events = run(pipeline)

    assert events[-1]["type"] == "completed"
    stats = summary_by_model(pipeline)["cand-a"]
    assert (stats["size_bytes"], stats["memory_bytes"], stats["vram_bytes"]) == (
        None,
        None,
        None,
    )
    assert results_by_model(pipeline)["cand-a"]["score"] == 80


# --- a judge on its own provider --------------------------------------------


def test_an_openai_judge_serves_the_judge_calls_and_candidates_stay_local():
    local = FakeOllama()
    judge = FakeOllama()
    pipeline = Pipeline(local)

    events = run(pipeline, make_payload(judge_provider="remote"), judge)

    assert events[-1]["type"] == "completed"
    assert len(judge.reference_calls) == 1
    assert len(judge.grading_calls) == 2
    assert len(judge.summary_calls) == 1
    assert judge.candidate_calls == []
    assert local.reference_calls == []
    assert local.grading_calls == []
    assert local.summary_calls == []
    assert len(local.candidate_calls) == 2
    results = load(pipeline, "evaluation_results.json")
    assert (results["mode"], results["judge_provider"]) == ("cloud", "remote")


@pytest.mark.parametrize(
    "kind, expected",
    [("local", True), ("remote", False)],
)
def test_judge_is_a_candidate_only_when_both_use_the_same_provider(kind, expected):
    pipeline = Pipeline(FakeOllama())
    payload = make_payload(candidates=["judge", "cand-a"], judge_provider=kind)

    run(pipeline, payload, FakeOllama() if kind == "remote" else None)

    results = load(pipeline, "evaluation_results.json")
    assert results["judge_is_candidate"] is expected


def test_the_context_guard_applies_only_to_providers_that_truncate():
    judge = FakeOllama(grades=[ok(grade_json(90), prompt_tokens=JUDGE_NUM_CTX)])
    judge.truncates_prompts = False
    pipeline = Pipeline(FakeOllama())

    run(pipeline, make_payload(candidates=["cand-a"], judge_provider="remote"), judge)

    cand_a = results_by_model(pipeline)["cand-a"]
    assert (cand_a["status"], cand_a["score"]) == ("ok", 90)


def test_history_lives_in_the_data_directory():
    pipeline = Pipeline(FakeOllama())

    assert Path(pipeline.history_dir) == Path("data/history")


def test_results_describe_how_the_run_was_made():
    pipeline = Pipeline(FakeOllama())

    run(pipeline)

    data = saved(pipeline)
    info = data["run"]
    assert info["started_at"] <= data["finished_at"]
    assert info["lmao_version"] == lmao_version()
    assert info["providers"] == [
        {
            "id": "local",
            "kind": "ollama",
            "exposure": None,
            "can_unload": True,
            "runtime": {"name": None, "version": "0.0.0-test"},
        }
    ]
    assert data["settings"]["judge"] == {
        "temperature": 0,
        "seed": JUDGE_SEED,
        "context_length": JUDGE_NUM_CTX,
        "max_output_tokens": JUDGE_NUM_PREDICT,
        "think": False,
    }
    assert data["settings"]["candidates"]["cand-a"] == {
        "max_output_tokens": 1000,
        "think": False,
    }


# --- stop and resume --------------------------------------------------------


class StopAfter(FakeOllama):
    """Asks the run to stop right after the first candidate answer."""

    def __init__(self, cancel, **kwargs):
        super().__init__(**kwargs)
        self.cancel = cancel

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
        result = super().generate(
            model, prompt, system_prompt, format, think, options, keep_alive, timeout
        )
        if self.candidate_calls:
            self.cancel.set()
        return result


def run_with(pipeline, payload, task_id=TASK_ID, **kwargs):
    events = []
    pipeline.run_evaluation(
        task_id, payload, lambda task_id, event: events.append(event), **kwargs
    )
    return events


def resume_with(pipeline, task_id=TASK_ID, **kwargs):
    events = []
    pipeline.resume_evaluation(
        task_id, lambda task_id, event: events.append(event), **kwargs
    )
    return events


def test_a_stopped_run_is_saved_and_unloads_its_models():
    cancel = threading.Event()
    ollama = StopAfter(cancel)
    pipeline = Pipeline(ollama)

    events = run_with(pipeline, two_questions(), cancel=cancel)

    assert events[-1]["type"] == "cancelled"
    assert events[-1]["progress"] == {"done": 3, "total": 11}
    data = saved(pipeline)
    assert (data["status"], data["progress"]) == (
        "stopped",
        {"done": 3, "total": 11},
    )
    assert data["finished_at"] is not None
    assert sorted(finished_steps(pipeline)) == [
        "answer:cand-a:q1",
        "reference:judge:q1",
        "reference:judge:q2",
    ]
    assert data["summary"]["text"] == ""
    assert [m["model"] for m in data["summary"]["models"]] == ["cand-a", "cand-b"]
    assert ollama.loaded == set()
    assert ollama.grading_calls == []


def test_a_run_stopped_before_its_first_step_does_nothing():
    cancel = threading.Event()
    cancel.set()
    ollama = FakeOllama()
    pipeline = Pipeline(ollama)

    events = run_with(pipeline, make_payload(), cancel=cancel)

    assert [e["type"] for e in events] == ["cancelled"]
    assert ollama.reference_calls == []
    assert ollama.candidate_calls == []
    assert finished_steps(pipeline) == set()


def test_the_run_is_saved_after_every_step():
    pipeline = Pipeline(FakeOllama())
    seen = []

    def on_event(task_id, event):
        if event["type"] in ("reference_done", "answer_done"):
            data = saved(pipeline)
            seen.append((event["type"], data["status"], data["progress"]["done"]))

    pipeline.run_evaluation(TASK_ID, make_payload(), on_event)

    assert seen == [
        ("reference_done", "running", 1),
        ("answer_done", "running", 2),
        ("answer_done", "running", 3),
    ]


@pytest.mark.parametrize("provider", [None, "remote"])
def test_a_resumed_run_equals_an_uninterrupted_one(provider):
    extra = {"judge_provider": provider} if provider else {}
    whole = Pipeline(FakeOllama())
    whole_id = "run_whole_20260101_000000"
    run_with(whole, two_questions(**extra), task_id=whole_id)
    expected = saved(whole, whole_id)

    cancel = threading.Event()
    first = Pipeline(StopAfter(cancel))
    run_with(first, two_questions(**extra), cancel=cancel)
    assert saved(first)["status"] == "stopped"

    resumed_ollama = FakeOllama()
    resumed = Pipeline(resumed_ollama)
    events = resume_with(resumed)

    result = saved(resumed)
    assert events[-1]["type"] == "completed"
    assert result["status"] == "completed"
    assert result["progress"] == {"done": 11, "total": 11}
    assert stable(result["questions_results"]) == stable(expected["questions_results"])
    assert result["summary"] == expected["summary"]
    assert result["metrics"] == expected["metrics"]
    assert resumed_ollama.candidate_calls  # something was left to answer
    assert len(resumed_ollama.candidate_calls) < 4


def test_resume_does_not_reload_a_judge_with_nothing_left_to_do():
    cancel = threading.Event()
    first = Pipeline(StopAfter(cancel))
    run_with(first, two_questions(), cancel=cancel)
    resumed_ollama = FakeOllama()

    resume_with(Pipeline(resumed_ollama))

    # References were done: the judge is loaded once, for grading and the summary.
    assert resumed_ollama.reference_calls == []
    assert resumed_ollama.loads == {"judge": 1, "cand-a": 1, "cand-b": 1}


def test_a_run_that_failed_can_be_resumed():
    pipeline = Pipeline(FakeOllama(answers={"cand-a": RuntimeError("boom")}))

    with pytest.raises(RuntimeError):
        run_with(pipeline, make_payload())

    data = saved(pipeline)
    assert data["status"] == "error"
    assert data["error"] == "RuntimeError."
    assert data["progress"] == {"done": 1, "total": 6}
    resumed = Pipeline(FakeOllama())
    events = resume_with(resumed)
    assert events[-1]["type"] == "completed"
    assert saved(resumed)["status"] == "completed"


def test_replay_events_rebuild_the_stream_of_a_stopped_run():
    cancel = threading.Event()
    pipeline = Pipeline(StopAfter(cancel))
    run_with(pipeline, two_questions(), cancel=cancel)

    store = Store.open(run_path(pipeline.history_dir, TASK_ID))
    try:
        events = replay_events(store)
    finally:
        store.close()

    assert [(e["type"], e["model"], e["question"]) for e in events] == [
        ("reference_done", "judge", "q1"),
        ("reference_done", "judge", "q2"),
        ("answer_done", "cand-a", "q1"),
    ]
    assert [e["progress"] for e in events] == [
        {"done": 1, "total": 11},
        {"done": 2, "total": 11},
        {"done": 3, "total": 11},
    ]
    assert (events[0]["success"], events[0]["source"]) == (True, "generated")


def test_replay_counts_a_skipped_grading_without_an_event():
    pipeline = Pipeline(FakeOllama(answers={"cand-b": fail("oom")}))
    run_with(pipeline, make_payload())

    store = Store.open(run_path(pipeline.history_dir, TASK_ID))
    try:
        events = replay_events(store)
    finally:
        store.close()

    assert [e["type"] for e in events] == [
        "reference_done",
        "answer_done",
        "answer_done",
        "grading_done",
        "summary_done",
    ]
    assert (events[2]["success"], events[2]["error"]) == (False, "oom")
    assert events[-1]["progress"] == {"done": 6, "total": 6}


def test_judge_kwargs_are_what_every_judge_call_sends():
    kwargs = judge_kwargs(GRADER_SYSTEM, 1, GRADE_SCHEMA)

    assert kwargs["system_prompt"] == GRADER_SYSTEM
    assert kwargs["format"] == GRADE_SCHEMA
    assert kwargs["think"] is False
    assert kwargs["options"]["seed"] == JUDGE_SEED + 1


def test_a_resumed_run_keeps_how_it_was_made():
    cancel = threading.Event()
    first = Pipeline(StopAfter(cancel))
    run_with(first, two_questions(), cancel=cancel)
    stopped = saved(first)

    resumed = Pipeline(FakeOllama())
    resume_with(resumed)

    assert saved(resumed)["run"]["started_at"] == stopped["run"]["started_at"]


# --- streaming and cutting an answer off ------------------------------------


class CancelMidAnswer(FakeOllama):
    """Cuts the first candidate answer off, as a real stream does on stop."""

    def generate_stream(self, model, prompt, *args, cancel=None, **kwargs):
        cancel.set()
        return {"success": False, "cancelled": True, "error": "Cancelled."}


def test_candidate_tokens_are_streamed_between_answer_start_and_answer_done():
    ollama = FakeOllama(answers={"cand-a": ok("one two three")})
    ollama.stream_tokens = True

    events = run(Pipeline(ollama), make_payload(candidates=["cand-a"]))

    types = [e["type"] for e in events]
    tokens = [e for e in events if e["type"] == "answer_token"]
    assert "".join(e["text"] for e in tokens) == "one two three"
    assert all(
        (e["phase"], e["model"], e["question"]) == ("answer", "cand-a", "q1")
        for e in tokens
    )
    assert (
        types.index("answer_start")
        < types.index("answer_token")
        < types.index("answer_done")
    )


def test_a_run_cut_off_in_the_middle_of_an_answer_saves_no_partial_answer():
    cancel = threading.Event()
    ollama = CancelMidAnswer()
    pipeline = Pipeline(ollama)

    events = run_with(pipeline, two_questions(), cancel=cancel)

    assert events[-1]["type"] == "cancelled"
    assert events[-1]["progress"] == {"done": 2, "total": 11}
    assert "answer_done" not in [e["type"] for e in events]
    data = saved(pipeline)
    assert data["status"] == "stopped"
    assert sorted(finished_steps(pipeline)) == [
        "reference:judge:q1",
        "reference:judge:q2",
    ]
    assert [q["results"] for q in data["questions_results"]] == [[], []]
    assert "cand-a" in ollama.unloaded

    resumed = Pipeline(FakeOllama())
    events = resume_with(resumed)

    assert events[-1]["type"] == "completed"
    done = saved(resumed)
    assert all(len(q["results"]) == 2 for q in done["questions_results"])


# --- two providers ----------------------------------------------------------


def test_each_phase_uses_its_own_provider_and_unloads_from_it():
    candidate = FakeOllama()
    judge = FakeOllama()
    events = []

    base = build_project(make_payload(), PROVIDERS)
    project = dataclasses.replace(
        base,
        providers=(
            ProjectProvider("local", "ollama", None),
            ProjectProvider("judge", "ollama", None),
        ),
        judges=(dataclasses.replace(base.judges[0], provider="judge"),),
    )
    EvaluationPipeline(durable=False).run_evaluation(
        TASK_ID,
        project,
        lambda task_id, event: events.append(event),
        ProviderResolver({"local": candidate, "judge": judge}),
        mode="local",
    )

    assert events[-1]["type"] == "completed"
    assert len(candidate.candidate_calls) == 2
    assert candidate.reference_calls == []
    assert candidate.grading_calls == []
    assert candidate.summary_calls == []
    assert len(judge.reference_calls) == 1
    assert len(judge.grading_calls) == 2
    assert len(judge.summary_calls) == 1
    assert judge.candidate_calls == []
    # the judge is loaded twice (references, then grading and summary)
    assert judge.unloaded == ["judge", "judge"]
    assert sorted(candidate.unloaded) == ["cand-a", "cand-b"]
    # size, memory and version come from the candidate provider
    assert judge.footprint_calls == []
    assert candidate.footprint_calls == ["cand-a", "cand-b"]


@pytest.mark.parametrize("judge_provider", ["local", "remote"])
def test_a_full_run_never_reads_all_results(monkeypatch, judge_provider):
    def forbid(_self):
        raise AssertionError("Store.read_results() must not be called during a run")

    monkeypatch.setattr(Store, "read_results", forbid)
    pipeline = Pipeline(FakeOllama())
    events = run_with(pipeline, make_payload(judge_provider=judge_provider))

    assert events[-1]["type"] == "completed"


def test_live_and_replayed_events_agree_on_progress_with_skipped_grading():
    pipeline = Pipeline(FakeOllama(answers={"cand-b": fail("oom")}))
    live = run_with(pipeline, make_payload())
    live_done = [e for e in live if e["type"].endswith("_done")]

    store = Store.open(run_path(pipeline.history_dir, TASK_ID))
    try:
        replayed = replay_events(store)
    finally:
        store.close()

    assert [e["progress"] for e in live_done] == [e["progress"] for e in replayed]
    assert [e["type"] for e in live_done] == [e["type"] for e in replayed]


def test_an_overflow_reported_by_the_judge_is_not_retried():
    overflow = {
        "success": False,
        "error": "400: too long",
        "overflow": {"prompt_tokens": 9000, "context": 2048},
    }
    ollama = FakeOllama(grades=[overflow, ok(grade_json(40))])
    pipeline = Pipeline(ollama)

    run(pipeline)

    assert len(ollama.grading_calls) == 2
    cand_a = results_by_model(pipeline)["cand-a"]
    assert cand_a["status"] == "judge_error"
    assert "context window" in cand_a["error"]


def test_what_the_server_says_about_a_model_is_saved_with_the_run():
    info = {"cand-a": {"quantization": "Q4_K - Medium", "size_bytes": 5, "n_ctx": 2048}}
    pipeline = Pipeline(FakeOllama(info=info))

    run(pipeline)

    models = {m["model"]: m for m in saved(pipeline)["run"]["models"]}
    assert models["cand-a"]["quantization"] == "Q4_K - Medium"
    assert (models["cand-a"]["size_bytes"], models["cand-a"]["n_ctx"]) == (5, 2048)
    assert models["cand-b"]["quantization"] is None


def test_the_warnings_of_the_servers_are_saved_and_the_run_goes_on():
    pipeline = Pipeline(FakeOllama(notes=["loads models by itself"]))

    events = run(pipeline)

    assert events[-1]["type"] == "completed"
    assert saved(pipeline)["run"]["warnings"] == ["local: loads models by itself"]


class StubbornFake(FakeOllama):
    """Keeps cand-a in memory for the first `fails` attempts to unload it."""

    def __init__(self, fails, **kwargs):
        super().__init__(**kwargs)
        self.fails = fails
        self.attempts = 0

    def unload(self, model):
        if model == "cand-a":
            self.attempts += 1
            if self.attempts <= self.fails:
                return False
        return super().unload(model)


def test_an_unload_that_fails_once_is_tried_again_and_the_run_goes_on():
    ollama = StubbornFake(fails=1)

    events = run(Pipeline(ollama))

    assert events[-1]["type"] == "completed"
    assert ollama.attempts == 2


def test_a_model_that_stays_in_memory_ends_the_run_with_a_reason():
    ollama = StubbornFake(fails=2)
    pipeline = Pipeline(ollama)

    with pytest.raises(UnloadFailed):
        run(pipeline)

    data = saved(pipeline)
    assert (data["status"], data["error_kind"]) == ("error", "unload_failed")
    assert "cand-a" in data["error"]
    assert ollama.attempts == 2


def test_the_error_of_a_call_is_not_hidden_by_a_failed_unload():
    ollama = StubbornFake(fails=5, answers={"cand-a": RuntimeError("boom")})

    with pytest.raises(RuntimeError, match="boom"):
        run(Pipeline(ollama))

    assert ollama.attempts == 1


def test_without_reference_and_summary_the_judge_only_grades():
    pipeline = Pipeline(FakeOllama(grades=[ok(grade_json(90)), ok(grade_json(40))]))

    events = run(pipeline, make_payload(reference_judge=None, summary_judge=None))

    types = [event["type"] for event in events]
    assert "summary_start" not in types
    assert events[-2]["progress"] == {"done": 5, "total": 5}
    results = load(pipeline, "evaluation_results.json")
    question = results["questions_results"][0]
    assert question["reference"] == {"text": None, "source": "off"}
    assert question["no_reference"] is False
    assert results["summary"]["text"] == ""
    assert [m["n"] for m in results["summary"]["models"]] == [1, 1]


def _with_judges(payload, *models):
    base = build_project(payload, PROVIDERS)
    judges = tuple(
        dataclasses.replace(base.judges[0], id=f"j{i}", model=model)
        for i, model in enumerate(models, 1)
    )
    return dataclasses.replace(
        base,
        judges=judges,
        reference_judge="j1" if judges else None,
        summary_judge="j1" if judges else None,
    )


@pytest.mark.parametrize("mode", ["local", "cloud"])
def test_every_judge_grades_every_answer(mode):
    ollama = FakeOllama()
    events = []

    EvaluationPipeline(durable=False).run_evaluation(
        TASK_ID,
        _with_judges(make_payload(), "judge-a", "judge-b"),
        lambda task_id, event: events.append(event),
        ProviderResolver({"local": ollama}),
        mode=mode,
    )

    assert events[-1]["type"] == "completed"
    assert events[-2]["progress"] == {"done": 8, "total": 8}
    assert len(ollama.grading_calls) == 4
    graded = [e["judge"] for e in events if e["type"] == "grading_done"]
    assert sorted(graded) == ["j1", "j1", "j2", "j2"]


def test_a_run_without_a_judge_only_measures():
    ollama = FakeOllama()
    events = []

    EvaluationPipeline(durable=False).run_evaluation(
        TASK_ID,
        _with_judges(make_payload()),
        lambda task_id, event: events.append(event),
        ProviderResolver({"local": ollama}),
        mode="local",
    )

    assert events[-1]["type"] == "completed"
    assert events[-2]["progress"] == {"done": 3, "total": 3}
    assert ollama.grading_calls == []
    assert ollama.reference_calls == []
    assert ollama.summary_calls == []


class Ordered(FakeOllama):
    """Writes the model of every call into a log shared by several providers."""

    def __init__(self, log, **kwargs):
        super().__init__(**kwargs)
        self.log = log

    def generate(self, model, prompt, **kwargs):
        self.log.append(model)
        return super().generate(model, prompt, **kwargs)


def _run_queued(queues, judges, providers):
    project = _with_judges(make_payload(), *(model for model, _ in judges))
    project = dataclasses.replace(
        project,
        reference_judge=None,
        summary_judge=None,
        providers=tuple(ProjectProvider(p, "ollama", None) for p in providers),
        judges=tuple(
            dataclasses.replace(judge, provider=provider)
            for judge, (_, provider) in zip(project.judges, judges, strict=True)
        ),
    )
    events = []
    EvaluationPipeline(durable=False).run_evaluation(
        TASK_ID,
        project,
        lambda task_id, event: events.append(event),
        ProviderResolver(providers),
        mode="cloud",
        queues=queues,
    )
    assert events[-1]["type"] == "completed"
    assert events[-2]["progress"]["done"] == events[-2]["progress"]["total"]


def test_only_a_judge_on_the_hardware_of_a_candidate_waits():
    log = []
    graded = threading.Event()

    class Box(Ordered):
        def generate(self, model, prompt, **kwargs):
            result = super().generate(model, prompt, **kwargs)
            graded.set()
            return result

    class Local(Ordered):
        def generate(self, model, prompt, **kwargs):
            if model == "cand-b":
                assert graded.wait(timeout=5), "the other judge was blocked"
            return super().generate(model, prompt, **kwargs)

    _run_queued(
        {"j1": JudgeQueue("here", True), "j2": JudgeQueue("there", False)},
        [("held", "local"), ("free", "box")],
        {"local": Local(log), "box": Box(log)},
    )

    assert log.index("held") > max(log.index("cand-a"), log.index("cand-b"))
    assert log.index("free") < log.index("cand-b")
    assert (log.count("held"), log.count("free")) == (2, 2)


def test_judges_of_one_group_take_turns():
    log = []
    box = Ordered(log)

    _run_queued(
        {"j1": JudgeQueue("there"), "j2": JudgeQueue("there")},
        [("one", "box"), ("two", "box")],
        {"local": Ordered(log), "box": box},
    )

    assert [m for m in log if m in ("one", "two")] == ["one", "one", "two", "two"]
    assert box.unloaded == ["one", "two"]


def test_a_run_waits_for_the_human_and_summarizes_after_the_review():
    ollama = FakeOllama()
    pipeline = EvaluationPipeline(durable=False)
    project = dataclasses.replace(
        build_project(make_payload(), PROVIDERS), human=HumanReview(100)
    )
    events = []

    pipeline.run_evaluation(
        TASK_ID,
        project,
        lambda task_id, event: events.append(event),
        ProviderResolver({"local": ollama}),
        mode="local",
    )

    assert events[-1]["type"] == "review"
    assert events[-1]["review"]["pending"] == 2
    assert ollama.summary_calls == []
    store = Store.open(run_path(pipeline.history_dir, TASK_ID))
    assert store.status()["status"] == "awaiting_review"
    store.add_human_grade(store.next_review_item()["position"], 100)
    store.skip_reviews()
    store.close()

    pipeline.resume_evaluation(
        TASK_ID,
        lambda task_id, event: events.append(event),
        ProviderResolver({"local": ollama}),
    )

    assert events[-1]["type"] == "completed"
    assert len(ollama.summary_calls) == 1
    assert len(ollama.grading_calls) == 2


@pytest.mark.parametrize("role", ["reference", "summary"])
def test_a_judge_on_candidate_hardware_keeps_its_place_in_line(role):
    log = []
    ollama = Ordered(log)
    project = _with_judges(make_payload(), "held")
    project = dataclasses.replace(
        project,
        reference_judge="j1" if role == "reference" else None,
        summary_judge="j1" if role == "summary" else None,
    )
    events = []

    EvaluationPipeline(durable=False).run_evaluation(
        TASK_ID,
        project,
        lambda task_id, event: events.append(event),
        ProviderResolver({"local": ollama}),
        mode="cloud",
        queues={"j1": JudgeQueue("here", True)},
    )

    assert events[-1]["type"] == "completed"
    if role == "reference":
        # The references come before the first candidate is loaded.
        assert log[:2] == ["held", "cand-a"]
        assert ollama.unloaded[0] == "held"
    else:
        # Grading and the summary come after the last candidate.
        assert log == ["cand-a", "cand-b", "held", "held", "held"]
    assert ollama.max_loaded == 1


def test_a_resumed_run_follows_a_lane_change():
    log = []
    cancel = threading.Event()

    class Stopping(Ordered):
        def generate(self, model, prompt, **kwargs):
            if model == "cand-a":
                cancel.set()
            return super().generate(model, prompt, **kwargs)

    pipeline = EvaluationPipeline(durable=False)
    project = dataclasses.replace(
        _with_judges(make_payload(), "judge-a"),
        reference_judge=None,
        summary_judge=None,
    )
    events = []
    pipeline.run_evaluation(
        TASK_ID,
        project,
        lambda task_id, event: events.append(event),
        ProviderResolver({"local": Stopping(log)}),
        cancel=cancel,
        mode="cloud",
        queues={"j1": JudgeQueue()},
    )
    assert events[-1]["type"] == "cancelled"
    log.clear()

    pipeline.resume_evaluation(
        TASK_ID,
        lambda task_id, event: events.append(event),
        ProviderResolver({"local": Ordered(log)}),
        queues={"j1": JudgeQueue("here", True)},
    )

    assert events[-1]["type"] == "completed"
    assert log == ["cand-b", "judge-a", "judge-a"]


@pytest.mark.parametrize("summary_judge", ["j1", None])
def test_a_run_can_skip_the_review(summary_judge):
    ollama = FakeOllama()
    project = dataclasses.replace(
        _with_judges(make_payload(), "judge-a"),
        summary_judge=summary_judge,
        human=HumanReview(100),
    )
    events = []

    EvaluationPipeline(durable=False).run_evaluation(
        TASK_ID,
        project,
        lambda task_id, event: events.append(event),
        ProviderResolver({"local": ollama}),
        mode="local",
        skip_review=True,
    )

    assert events[-1]["type"] == "completed"
    assert len(ollama.summary_calls) == (1 if summary_judge else 0)
