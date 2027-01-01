"""Unit tests for the settings registry, execution limits, think and concurrency."""

import dataclasses
import sqlite3
import threading

import pytest
from payloads import judged

from core.evaluator import EvaluationPipeline
from core.form import build_project
from core.judge import judge_options
from core.project import (
    _PARAMS,
    Execution,
    ProjectError,
    _is_int,
    answer_input_sha256,
    parse_project,
    to_text,
)
from core.project import Provider as ProjectProvider
from core.prompts import GRADER_SYSTEM, REFERENCE_SYSTEM, SUMMARY_SYSTEM
from core.provider import Provider, ProviderResolver, split_params
from core.settings import (
    DEFAULT_GRADE_ATTEMPTS,
    DEFAULT_REFERENCE_ATTEMPTS,
    SCOPE_CANDIDATE,
    SCOPE_EXECUTION,
    SCOPE_JUDGE,
    SCOPE_SCORING,
    SETTINGS,
    default_of,
    param_specs,
    resolve_execution,
)
from core.store import run_path

PROVIDERS = {
    "local": ProjectProvider("local", "ollama", "http://localhost:11434"),
    "remote": ProjectProvider("remote", "openai_compat", "https://api.example.com/v1"),
}


def _payload(judge_provider="local", candidates=("cand-a",), questions=1):
    return judged(
        {
            "judge_provider": judge_provider,
            "judge": "judge",
            "candidate_provider": "local",
            "candidates": list(candidates),
            "test_cases": [{"question": f"Q{i}?"} for i in range(1, questions + 1)],
        }
    )


class _RecordingProvider(Provider):
    def __init__(self, *, fail_grades=False, fail_refs=False):
        self.fail_grades = fail_grades
        self.fail_refs = fail_refs
        self.timeouts = []
        self.think_values = []
        self.options_seen = []
        self.grade_attempts = 0
        self.ref_attempts = 0

    def get_models(self):
        return ["judge", "cand-a"]

    def generate(self, model, prompt, **kwargs):
        self.timeouts.append(kwargs.get("timeout"))
        self.think_values.append(kwargs.get("think"))
        self.options_seen.append(kwargs.get("options"))
        system_prompt = kwargs.get("system_prompt", "")
        metrics = {
            "total_time_sec": 0.1,
            "load_time_sec": 0.0,
            "eval_time_sec": 0.1,
            "tokens_generated": 5,
            "tokens_per_second": 50.0,
        }
        if kwargs.get("format") is not None or system_prompt.startswith(GRADER_SYSTEM):
            self.grade_attempts += 1
            if self.fail_grades:
                return {"success": False, "error": "boom"}
            return {
                "success": True,
                "response_text": (
                    '{"category": "perfect", "score": 95, "comment": "ok"}'
                ),
                "done_reason": "stop",
                "prompt_eval_count": 10,
                "metrics": metrics,
            }
        if system_prompt == SUMMARY_SYSTEM:
            return {
                "success": True,
                "response_text": "Summary.",
                "done_reason": "stop",
                "prompt_eval_count": 10,
                "metrics": metrics,
            }
        if system_prompt == REFERENCE_SYSTEM:
            self.ref_attempts += 1
            if self.fail_refs:
                return {"success": False, "error": "boom"}
            return {
                "success": True,
                "response_text": "Reference.",
                "done_reason": "stop",
                "prompt_eval_count": 10,
                "metrics": metrics,
            }
        return {
            "success": True,
            "response_text": "Answer.",
            "done_reason": "stop",
            "prompt_eval_count": 10,
            "metrics": metrics,
        }


def test_registry_covers_every_project_param_and_keeps_old_defaults():
    assert set(param_specs()) == set(_PARAMS)
    assert all(s.label and s.description for s in SETTINGS)
    assert default_of(SCOPE_CANDIDATE, "max_output_tokens") == 1000
    assert default_of(SCOPE_CANDIDATE, "think") is False
    assert default_of(SCOPE_JUDGE, "temperature") == 0
    assert default_of(SCOPE_JUDGE, "seed") == 42
    assert default_of(SCOPE_JUDGE, "context_length") == 8192
    assert default_of(SCOPE_JUDGE, "max_output_tokens") == 1000
    assert default_of(SCOPE_JUDGE, "think") is False
    assert default_of(SCOPE_EXECUTION, "workers") == 4
    assert default_of(SCOPE_EXECUTION, "timeout_s") == 600
    assert DEFAULT_REFERENCE_ATTEMPTS == 2
    assert DEFAULT_GRADE_ATTEMPTS == 3
    assert default_of(SCOPE_SCORING, "pass_min_score") == 70
    assert default_of(SCOPE_SCORING, "critical_below") == 40
    assert default_of(SCOPE_SCORING, "pass_rate") == 0.7
    assert default_of(SCOPE_SCORING, "min_questions") == 5


def test_think_is_boolean_in_hash_and_excluded_from_options():
    assert _is_int(True) is False
    project = build_project(_payload(), PROVIDERS)
    assert project.judges[0].params["think"] is False
    assert project.candidates[0].params["think"] is False

    cand_think, cand_opts = split_params(project.candidates[0].params)
    assert cand_think is False
    assert cand_opts == {"num_predict": 1000}

    judge_think, judge_opts = split_params(project.judges[0].params)
    assert judge_think is False
    assert judge_opts == judge_options()

    h_false = answer_input_sha256(project, project.candidates[0], project.questions[0])
    updated_cand = dataclasses.replace(
        project.candidates[0],
        params={**project.candidates[0].params, "think": True},
    )
    h_true = answer_input_sha256(project, updated_cand, project.questions[0])
    assert h_false != h_true

    bad_text = to_text(project).replace('"think": false', '"think": 1')
    with pytest.raises(ProjectError, match="think"):
        parse_project(bad_text)


def test_execution_timeout_and_retries_reach_calls(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    base = build_project(_payload(), PROVIDERS)
    project = dataclasses.replace(
        base, execution=Execution(workers=1, timeout_s=45, retries=0)
    )
    fake = _RecordingProvider(fail_grades=True, fail_refs=True)
    events = []

    EvaluationPipeline(durable=False).run_evaluation(
        "run_exec",
        project,
        lambda _tid, e: events.append(e),
        ProviderResolver({"local": fake}),
        mode="local",
    )

    assert events[-1]["type"] == "completed"
    assert fake.ref_attempts == 1
    assert fake.grade_attempts == 1
    assert all(t == 45 for t in fake.timeouts)

    resolved_default = resolve_execution(Execution())
    assert (resolved_default.reference_attempts, resolved_default.grade_attempts) == (
        2,
        3,
    )
    clamped = resolve_execution(Execution(workers=-2, timeout_s=0, retries=-5))
    assert (
        clamped.workers,
        clamped.timeout_s,
        clamped.reference_attempts,
        clamped.grade_attempts,
    ) == (1, 1, 1, 1)


def test_concurrency_recorded_on_calls_for_local_and_cloud_workers_1(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    for idx, judge_provider in enumerate(("local", "remote"), 1):
        base = build_project(
            _payload(judge_provider=judge_provider, questions=2), PROVIDERS
        )
        project = dataclasses.replace(base, execution=Execution(workers=1))
        fake = _RecordingProvider()
        run_id = f"run_conc_{idx}"
        EvaluationPipeline(durable=False).run_evaluation(
            run_id,
            project,
            lambda _tid, _e: None,
            ProviderResolver({p.id: fake for p in project.providers}),
            mode="local" if judge_provider == "local" else "cloud",
        )
        db = sqlite3.connect(run_path("data/history", run_id))
        rows = db.execute("SELECT kind, concurrency FROM calls").fetchall()
        db.close()
        assert rows
        assert all(conc == 1 for _, conc in rows)


def test_cloud_workers_4_bounds_and_reaches_concurrency_4(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    barrier = threading.Barrier(4, timeout=5)

    class _BarrierJudge(_RecordingProvider):
        def generate(self, model, prompt, **kwargs):
            if kwargs.get("format") is not None:
                barrier.wait()
            return super().generate(model, prompt, **kwargs)

    base = build_project(_payload(judge_provider="remote", questions=4), PROVIDERS)
    project = dataclasses.replace(base, execution=Execution(workers=4))
    fake = _BarrierJudge()
    EvaluationPipeline(durable=False).run_evaluation(
        "run_conc_4",
        project,
        lambda _tid, _e: None,
        ProviderResolver({p.id: fake for p in project.providers}),
        mode="cloud",
    )
    db = sqlite3.connect(run_path("data/history", "run_conc_4"))
    grade_conc = [
        row[0]
        for row in db.execute("SELECT concurrency FROM calls WHERE kind = 'grade'")
    ]
    db.close()
    assert len(grade_conc) == 4
    assert all(1 <= c <= 4 for c in grade_conc)
    assert max(grade_conc) == 4
