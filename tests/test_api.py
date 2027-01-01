"""
Unit tests for the Flask API endpoints.

The Ollama client and the worker thread are replaced, and every test runs on a
fresh app in an empty temporary working directory (see ``conftest.py``), so
nothing here touches a real Ollama or the real ``data/`` folder.
"""

import json
import os
import re
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from payloads import judged

from api import evaluation
from api.clients import RunFacts
from api.validation import sanitize_tag, validate_payload
from core.evaluator import JudgeQueue
from core.export import EXTENSIONS
from core.ollama_client import OllamaClient
from core.openai_client import OpenAIClient
from core.prompts import GRADE_SCHEMA
from core.provider import ProviderResolver
from core.snapshot import build_snapshot
from core.store import KIND_ANSWER, CallRecord

FACTS = RunFacts("local", {"local": "loopback"}, [])


def _write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _parse_sse(response):
    body = response.get_data(as_text=True)
    return [
        json.loads(line[len("data: ") :])
        for line in body.splitlines()
        if line.startswith("data: ")
    ]


def _payload(**overrides):
    payload = {
        "judge_provider": "local",
        "judge": "j",
        "candidate_provider": "local",
        "candidates": ["m"],
        "test_cases": [{"tag": "My Tag!", "question": "Q"}],
    }
    payload.update(overrides)
    return judged(payload)


@pytest.fixture
def installed_models(local):
    with patch.object(OllamaClient, "get_models", return_value=["j", "m"]):
        yield


@pytest.fixture
def spawn(services):
    """Records the worker the API would start instead of starting it."""
    services.spawn = MagicMock()
    return services.spawn


# --- health and index -------------------------------------------------------


def test_health_check_returns_200(client):
    """
    Test that the /health endpoint returns a 200 OK status
    and the correct JSON response.
    """
    response = client.get("/health")

    assert response.status_code == 200
    assert response.is_json
    assert response.get_json() == {"status": "ok"}


def test_index_page_loads(client):
    """
    Test that the root URL (/) serves the index.html page.
    """
    response = client.get("/")

    assert response.status_code == 200
    # The response should contain some standard HTML tags
    assert b"<!DOCTYPE html>" in response.data or b"<html" in response.data


# --- helpers ----------------------------------------------------------------


@pytest.mark.parametrize(
    "tag, expected",
    [
        ("", "run"),
        ("   ", "run"),
        (None, "run"),
        (42, "run"),
        ("python_test", "python_test"),
        ("My Tag!", "My_Tag_"),
        ("../etc/passwd", "___etc_passwd"),
        ("x" * 60, "x" * 40),
    ],
)
def test_sanitize_tag(tag, expected):
    assert sanitize_tag(tag) == expected


def test_publish_appends_event_with_timestamp(registry):
    registry.add("t")

    registry.publish("t", {"type": "info", "message": "hi"})

    [event] = registry.get("t").events
    assert event["message"] == "hi"
    assert "timestamp" in event
    assert registry.get("t").status == "started"


@pytest.mark.parametrize("final_type", ["completed", "error"])
def test_publish_marks_task_finished(registry, final_type):
    registry.add("t")

    registry.publish("t", {"type": final_type, "message": "x"})

    assert registry.get("t").status == final_type


def test_publish_ignores_unknown_task(registry):
    registry.publish("missing", {"type": "info"})

    assert registry.ids() == []


def test_run_task_runs_the_pipeline(services):
    facts = RunFacts("cloud", {"local": "loopback"}, ["note"])

    with patch.object(services.pipeline, "run_evaluation") as run_evaluation:
        evaluation.run_task(services, "t", "project", "provider", facts)

    run_evaluation.assert_called_once_with(
        "t",
        "project",
        services.registry.publish,
        "provider",
        cancel=None,
        mode="cloud",
        exposures={"local": "loopback"},
        notes=["note"],
        queues=None,
    )


def test_run_task_without_a_project_resumes_the_saved_run(services):
    facts = RunFacts("local", {}, ["note"])

    with patch.object(services.pipeline, "resume_evaluation") as resume_evaluation:
        evaluation.run_task(services, "t", None, "provider", facts)

    resume_evaluation.assert_called_once_with(
        "t",
        services.registry.publish,
        "provider",
        cancel=None,
        notes=["note"],
        queues=None,
    )


def test_run_task_reports_a_crash_to_the_stream(services, registry):
    registry.add("t")

    with patch.object(
        services.pipeline, "run_evaluation", side_effect=RuntimeError("boom")
    ):
        evaluation.run_task(services, "t", {}, "providers", FACTS)

    [event] = registry.get("t").events
    assert event["type"] == "error"
    assert event["message"] == "Evaluation failed: RuntimeError."
    assert registry.get("t").status == "error"


# --- /api/evaluate ----------------------------------------------------------


def test_evaluate_rejects_empty_payload(client):
    response = client.post("/api/evaluate", json={})

    assert response.status_code == 400
    assert response.get_json() == {"error": "Invalid JSON payload"}


def test_evaluate_rejects_non_object_payload(client):
    response = client.post("/api/evaluate", json=[1, 2])

    assert response.status_code == 400
    assert response.get_json() == {"error": "Invalid JSON payload"}


def test_evaluate_rejects_non_json_request(client):
    response = client.post("/api/evaluate", data="not json")

    assert response.status_code == 415


@pytest.mark.parametrize(
    "overrides",
    [
        {"judge": None},
        {"judge": ""},
        {"judge": 5},
        {"candidates": []},
        {"candidates": "m"},
        {"candidates": [1]},
        {"test_cases": []},
        {"test_cases": ["Q"]},
        {"test_cases": [{"question": "  "}]},
        {"test_cases": [{"question": 5}]},
        {"test_cases": [{"question": "Q", "tag": 5}]},
        {"test_cases": [{"question": "Q", "reference": None}]},
        {"base_rationale": 5},
        {"judge_provider": 5},
        {"judge_provider": "Bad Id"},
        {"candidate_provider": None},
    ],
)
def test_evaluate_rejects_invalid_payload(client, registry, overrides):
    response = client.post("/api/evaluate", json=_payload(**overrides))

    assert response.status_code == 400
    assert response.get_json()["error"]
    assert registry.ids() == []


def test_evaluate_rejects_a_provider_that_is_not_connected(client, registry):
    response = client.post("/api/evaluate", json=_payload())

    assert response.status_code == 400
    assert response.get_json() == {"error": "unknown provider 'local'."}
    assert registry.ids() == []


def test_evaluate_rejects_models_that_are_not_installed(client, local, registry):
    with patch.object(OllamaClient, "get_models", return_value=["j"]):
        response = client.post("/api/evaluate", json=_payload())

    assert response.status_code == 400
    assert response.get_json() == {"error": "Models are not installed: m."}
    assert registry.ids() == []


def test_evaluate_starts_background_task(
    client, services, registry, installed_models, spawn
):
    response = client.post("/api/evaluate", json=_payload())

    assert response.status_code == 202
    body = response.get_json()
    assert body["status"] == "started"
    assert body["mode"] == "local"
    task_id = body["task_id"]
    assert re.fullmatch(r"run_My_Tag__\d{8}_\d{6}", task_id)
    task = registry.get(task_id)
    assert task.status == "started"
    assert task.events[0]["type"] == "info"
    args = spawn.call_args.args
    assert args[:3] == (evaluation.run_task, services, task_id)
    project, providers, facts = args[3:]
    assert (project.judges[0].provider, project.judges[0].model) == ("local", "j")
    assert [(c.provider, c.model) for c in project.candidates] == [("local", "m")]
    assert project.provider("local").base_url == "http://localhost:11434"
    assert isinstance(providers, ProviderResolver)
    assert providers.ids == ("local",)
    assert isinstance(providers.get("local"), OllamaClient)
    assert facts[:3] == FACTS[:3]
    assert facts.queues == {"judge": JudgeQueue("this_host", True)}


def test_evaluate_lets_the_judge_live_on_another_provider(
    client, installed_models, remote, spawn
):
    payload = _payload(judge="gpt-4.1-mini", judge_provider="remote")

    response = client.post("/api/evaluate", json=payload)

    assert response.status_code == 202
    project, providers, facts = spawn.call_args.args[3:]
    assert (project.judges[0].provider, project.judges[0].model) == (
        "remote",
        "gpt-4.1-mini",
    )
    assert project.provider("remote").kind == "openai_compat"
    assert providers.get("local").base_url == "http://localhost:11434"
    judge = providers.get("remote")
    assert isinstance(judge, OpenAIClient)
    assert judge.api_key == "sk-secret-1234"
    assert facts[:3] == ("cloud", {"local": "loopback", "remote": "network"}, [])
    assert facts.queues == {"judge": JudgeQueue()}


def test_evaluate_waits_for_the_confirmation_of_a_network_provider(
    client, services, registry, installed_models, spawn
):
    services.providers.add("remote", "openai_compat", "https://api.example.com/v1")

    response = client.post("/api/evaluate", json=_payload(judge_provider="remote"))

    assert response.status_code == 409
    assert response.get_json()["code"] == "confirmation_required"
    assert registry.ids() == []
    spawn.assert_not_called()


def test_evaluate_still_checks_the_candidates_of_a_judge_on_an_api(
    client, local, remote
):
    with patch.object(OllamaClient, "get_models", return_value=[]):
        response = client.post("/api/evaluate", json=_payload(judge_provider="remote"))

    assert response.status_code == 400
    assert response.get_json() == {"error": "Models are not installed: m."}


@pytest.mark.parametrize(
    "test_cases",
    [[{"question": "Q"}], [{"question": "Q", "tag": "  "}]],
)
def test_evaluate_uses_default_tag_when_none_is_usable(
    client, installed_models, spawn, test_cases
):
    response = client.post("/api/evaluate", json=_payload(test_cases=test_cases))

    assert response.status_code == 202
    assert re.fullmatch(r"run_run_\d{8}_\d{6}", response.get_json()["task_id"])


# --- /api/budget ------------------------------------------------------------


@pytest.mark.parametrize(
    "overrides",
    [
        {"judge": None},
        {"candidates": []},
        {"test_cases": []},
        {"judge_provider": "yes"},
    ],
)
def test_budget_rejects_an_invalid_payload(client, overrides):
    response = client.post("/api/budget", json=_payload(**overrides))

    assert response.status_code == 400
    assert response.get_json()["error"]


def test_budget_rejects_an_empty_payload(client):
    response = client.post("/api/budget", json={})

    assert response.status_code == 400
    assert response.get_json() == {"error": "Invalid JSON payload"}


def test_budget_counts_calls_and_tokens_for_a_local_judge(client, local):
    response = client.post("/api/budget", json=_payload())

    assert response.status_code == 200
    body = response.get_json()
    assert body["judge_calls"] == {
        "references": 1,
        "grades": 1,
        "summary": 1,
        "total": 3,
    }
    assert body["tokens"]["total"]["low"] > 0
    assert body["leaves_machine"] is False
    assert body["cost"] is None


def test_budget_prices_a_judge_from_the_prices_of_its_provider(
    client, services, local, remote
):
    services.providers.update("remote", {"price_in": 2.0, "price_out": 8.0})

    body = client.post("/api/budget", json=_payload(judge_provider="remote")).get_json()

    assert body["leaves_machine"] is True
    assert 0 < body["cost"]["low"] <= body["cost"]["high"]


def test_budget_has_no_cost_without_prices(client, local, remote):
    body = client.post("/api/budget", json=_payload(judge_provider="remote")).get_json()

    assert body["leaves_machine"] is True
    assert body["cost"] is None


def test_budget_of_a_cloud_model_leaves_the_machine(client, local):
    body = client.post(
        "/api/budget", json=_payload(judge="gpt-oss:120b-cloud")
    ).get_json()

    assert body["leaves_machine"] is True
    assert body["cost"] is None


# --- /api/stream ------------------------------------------------------------


def test_stream_reports_unknown_task(client):
    response = client.get("/api/stream/nope")

    assert response.mimetype == "text/event-stream"
    assert _parse_sse(response) == [{"type": "error", "message": "Task not found"}]


def test_stream_replays_events_until_completion(client, registry):
    registry.add(
        "t1",
        status="completed",
        events=[
            {"type": "info", "message": "start"},
            {"type": "completed", "message": "done"},
            {"type": "info", "message": "never sent"},
        ],
    )

    response = client.get("/api/stream/t1")

    assert response.mimetype == "text/event-stream"
    assert [event["type"] for event in _parse_sse(response)] == ["info", "completed"]


def test_stream_stops_on_error_event(client, registry):
    registry.add("t2", status="error", events=[{"type": "error", "message": "boom"}])

    response = client.get("/api/stream/t2")

    assert _parse_sse(response) == [{"type": "error", "message": "boom"}]


def test_stream_sends_heartbeats_while_waiting(client, app, registry):
    app.config["HEARTBEAT_SEC"] = 0
    registry.add("t")

    def finish():
        time.sleep(0.2)
        registry.publish("t", {"type": "completed", "message": "done"})

    worker = threading.Thread(target=finish)
    worker.start()
    body = client.get("/api/stream/t").get_data(as_text=True)
    worker.join()

    assert ": ping" in body
    assert '"type": "completed"' in body


# --- /api/history -----------------------------------------------------------


def test_history_is_empty_without_history_directory(client):
    response = client.get("/api/history")

    assert response.status_code == 200
    assert response.get_json() == []


def test_history_lists_run_metadata(client, make_run):
    make_run(
        "run_python_test_20260101_120000",
        judge="judge-model",
        models=("m1", "m2"),
        questions=2,
        status="completed",
    )

    response = client.get("/api/history")

    assert response.get_json() == [
        {
            "task_id": "run_python_test_20260101_120000",
            "tag_name": "Python Test",
            "timestamp": "2026-01-01 12:00",
            "models_tested": 2,
            "questions_count": 2,
            "judge_model": "judge-model",
            "status": "completed",
            "progress": {"done": 0, "total": 11},
        }
    ]


def test_history_is_sorted_newest_first(client, make_run):
    for task_id in ("run_a_20260101_000000", "run_a_20260102_000000"):
        make_run(task_id)

    response = client.get("/api/history")

    assert [run["task_id"] for run in response.get_json()] == [
        "run_a_20260102_000000",
        "run_a_20260101_000000",
    ]


def test_history_copes_with_oddly_named_runs(client, make_run):
    make_run("run_x_notadate_nottime")
    _write_json(Path("data/history/weird/evaluation_results.json"), {})

    runs = {run["task_id"]: run for run in client.get("/api/history").get_json()}

    assert "weird" not in runs
    assert runs["run_x_notadate_nottime"]["tag_name"] == "X"
    assert runs["run_x_notadate_nottime"]["timestamp"] == "notadate nottime"


def test_history_skips_old_corrupted_and_incomplete_entries(client):
    _write_json(
        Path("data/history/run_old_20260101_000000/evaluation_results.json"),
        {"questions_results": []},
    )
    broken = Path("data/history/run_broken_20260101_000000.sqlite")
    broken.parent.mkdir(parents=True, exist_ok=True)
    broken.write_bytes(b"this is not a database" * 50)
    Path("data/history/run_empty_20260101_000000.sqlite").write_bytes(b"")
    Path("data/history/readme.txt").write_text("not a run", encoding="utf-8")

    response = client.get("/api/history")

    assert response.status_code == 200
    assert response.get_json() == []


# --- /api/results -----------------------------------------------------------


def test_results_rejects_unsafe_task_id(client):
    response = client.get("/api/results/.hidden")

    assert response.status_code == 400
    assert response.get_json() == {"error": "Invalid task_id"}


def test_results_returns_404_when_run_is_missing(client):
    response = client.get("/api/results/run_x_20260101_000000")

    assert response.status_code == 404
    assert response.get_json() == {"error": "Results not found or not ready"}


def test_results_returns_the_run_with_its_metrics(client, make_run):
    task_id = "run_x_20260101_000000"
    store = make_run(task_id, models=("m1",))

    response = client.get(f"/api/results/{task_id}")

    assert response.status_code == 200
    body = response.get_json()
    assert body == json.loads(json.dumps(build_snapshot(store)))
    assert "finished_steps" not in body
    assert body["candidates"] == ["m1"]
    assert body["metrics"]["m1"]["tokens_generated"] == 0


def test_results_hide_old_runs(client):
    task_id = "run_x_20260101_000000"
    _write_json(
        Path("data/history") / task_id / "evaluation_results.json",
        {"questions_results": []},
    )

    response = client.get(f"/api/results/{task_id}")

    assert response.status_code == 404


# --- /api/results/<id>/export -----------------------------------------------


def _save_run(make_run, task_id="run_x_20260101_000000"):
    store = make_run(task_id, models=("m1",), questions=1, tag="=SUM(1+1)")
    store.add_reference("q1", "Four.", "provided")
    call_id = store.add_call(
        KIND_ANSWER,
        CallRecord(
            "local",
            "m1",
            load_sec=0.0,
            eval_sec=0.02,
            total_sec=1.0,
            prompt_tokens=10,
            output_tokens=20,
            tokens_per_second=10.0,
        ),
    )
    answer_id = store.add_answer(
        "q1",
        "c1",
        status="ok",
        text="4",
        done_reason="stop",
        error=None,
        truncated=False,
        call_id=call_id,
        input_sha256="x",
    )
    store.add_grade(
        answer_id,
        "judge",
        status="ok",
        category="perfect",
        score=95,
        comment="fine",
        error=None,
        call_id=None,
    )
    return task_id


@pytest.mark.parametrize(
    "fmt, mimetype",
    [
        ("jsonl", "application/x-ndjson"),
        ("csv", "text/csv"),
        ("markdown", "text/markdown"),
        ("sqlite", "application/vnd.sqlite3"),
    ],
)
def test_export_sends_an_attachment(client, make_run, fmt, mimetype):
    task_id = _save_run(make_run)

    response = client.get(f"/api/results/{task_id}/export?format={fmt}")

    assert response.status_code == 200
    assert response.mimetype == mimetype
    assert response.headers["Content-Disposition"] == (
        f'attachment; filename="{task_id}.{EXTENSIONS[fmt]}"'
    )
    assert response.headers["X-Content-Type-Options"] == "nosniff"


def test_export_takes_a_selection_by_post(client, make_run):
    task_id = _save_run(make_run)
    body = {
        "format": "jsonl",
        "include": {"answers": False, "timings": False, "grades": False},
    }

    response = client.post(f"/api/results/{task_id}/export", json=body)

    types = [json.loads(line)["type"] for line in response.data.splitlines()]
    assert response.status_code == 200
    assert "question" in types
    assert not {"answer", "grade"} & set(types)


def test_export_preview_describes_the_file(client, make_run):
    task_id = _save_run(make_run)
    path = f"/api/results/{task_id}/export"

    preview = client.post(f"{path}/preview", json={"format": "jsonl"}).get_json()
    download = client.post(path, json={"format": "jsonl"})

    assert preview["filename"] == f"{task_id}.jsonl"
    assert preview["bytes"] == len(download.data)
    assert preview["check"] == {"runnable": True, "importable": True, "reason": None}


def test_a_partial_project_file_is_imported(client, local):
    text = '{"type": "lmao", "format": 2}\n{"type": "params", "seed": 42}\n'

    response = client.post("/api/project/import", json={"text": text})

    assert response.status_code == 200
    body = response.get_json()
    assert body["complete"] is False
    assert body["present"] == ["params"]
    assert body["candidate_params"]["seed"] == 42


def test_an_exported_file_with_results_is_imported_as_a_setup(client, make_run, local):
    task_id = _save_run(make_run)
    text = client.get(f"/api/results/{task_id}/export?format=jsonl").get_data(
        as_text=True
    )

    response = client.post("/api/project/import", json={"text": text})

    assert response.status_code == 200
    assert response.get_json()["candidates"] == ["m1"]
    assert response.get_json()["notes"] == ["the results in the file are not imported"]


@pytest.mark.parametrize("query", ["", "?format=", "?format=xml"])
def test_export_rejects_a_missing_or_unknown_format(client, make_run, query):
    task_id = _save_run(make_run)

    response = client.get(f"/api/results/{task_id}/export{query}")

    assert response.status_code == 400
    assert response.get_json() == {
        "error": "Unknown format. Use json, jsonl, csv, markdown, sqlite, pdf."
    }


@pytest.mark.parametrize(
    "body",
    [
        [1],
        {"format": 5},
        {"format": "csv", "include": []},
        {"format": "csv", "include": {"secrets": True}},
        {"format": "csv", "include": {"judge": 1}},
        {"format": "csv", "include": {"questions": ["q9"]}},
        {"format": "sqlite", "include": {"candidates": ["c9"]}},
    ],
)
@pytest.mark.parametrize("suffix", ["", "/preview"])
def test_export_rejects_a_bad_selection(client, make_run, body, suffix):
    task_id = _save_run(make_run)

    response = client.post(f"/api/results/{task_id}/export{suffix}", json=body)

    assert response.status_code == 400
    assert response.get_json()["error"]


def test_a_run_in_progress_is_not_exported(client, registry, make_run):
    task_id = _save_run(make_run)
    registry.add(task_id)
    path = f"/api/results/{task_id}/export"

    download = client.get(f"{path}?format=sqlite")
    preview = client.post(f"{path}/preview", json={"format": "csv"})

    assert download.status_code == preview.status_code == 409


def test_export_rejects_unsafe_task_id(client):
    response = client.get("/api/results/.hidden/export?format=csv")

    assert response.status_code == 400
    assert response.get_json() == {"error": "Invalid task_id"}


def test_export_returns_404_for_missing_and_old_runs(client):
    task_id = "run_old_20260101_000000"
    _write_json(
        Path("data/history") / task_id / "evaluation_results.json",
        {"questions_results": []},
    )

    missing = client.get("/api/results/run_x_20260101_000000/export?format=csv")
    old = client.get(f"/api/results/{task_id}/export?format=csv")

    assert missing.status_code == 404
    assert old.status_code == 404
    assert old.get_json() == {"error": "Results not found or not ready"}


# --- stop and resume --------------------------------------------------------

RESUME_ID = "run_x_20260101_000000"


def _save_partial(make_run, status="stopped", **kwargs):
    store = make_run(RESUME_ID, status=status, **kwargs)
    store.add_reference("q1", "R", "generated")
    return store


def test_cancel_sets_the_flag_and_announces_it(client, registry):
    task = registry.add("t")

    response = client.post("/api/evaluate/t/cancel")

    assert response.status_code == 202
    assert response.get_json() == {"task_id": "t", "status": "stopping"}
    assert task.cancel.is_set()
    assert [event["type"] for event in task.events] == ["cancelling"]
    assert task.status == "started"


def test_cancel_unknown_task_is_404(client):
    assert client.post("/api/evaluate/nope/cancel").status_code == 404


@pytest.mark.parametrize("status", ["completed", "error", "cancelled"])
def test_cancel_a_finished_task_is_409(client, registry, status):
    registry.add("t", status=status)

    response = client.post("/api/evaluate/t/cancel")

    assert response.status_code == 409
    assert response.get_json() == {"error": "The run is not in progress."}


def test_the_cancelled_event_finishes_the_task(registry):
    registry.add("t")

    registry.publish("t", {"type": "cancelled"})

    assert registry.get("t").status == "cancelled"


def test_stream_stops_on_the_cancelled_event(client, registry):
    registry.add(
        "t",
        status="cancelled",
        events=[
            {"type": "info", "message": "start"},
            {"type": "cancelled", "message": "Run stopped."},
            {"type": "info", "message": "never sent"},
        ],
    )

    events = _parse_sse(client.get("/api/stream/t"))

    assert [event["type"] for event in events] == ["info", "cancelled"]


def test_evaluate_is_refused_while_another_run_is_in_progress(
    client, registry, installed_models
):
    registry.add("live")

    response = client.post("/api/evaluate", json=_payload())

    assert response.status_code == 409
    assert response.get_json() == {"error": "A run is already in progress."}
    assert registry.ids() == ["live"]


def test_resume_starts_a_thread_with_the_saved_run(
    client, services, registry, installed_models, spawn, make_run
):
    _save_partial(make_run)

    response = client.post(f"/api/evaluate/{RESUME_ID}/resume")

    assert response.status_code == 202
    assert response.get_json() == {"task_id": RESUME_ID, "status": "started"}
    task = registry.get(RESUME_ID)
    assert task.status == "started"
    assert [event["type"] for event in task.events] == ["info", "reference_done"]
    assert not task.cancel.is_set()
    args = spawn.call_args.args
    assert args[:4] == (evaluation.run_task, services, RESUME_ID, None)
    assert isinstance(args[4], ProviderResolver)
    assert args[4].ids == ("local",)
    assert len(args) == 6
    assert args[5][:3] == FACTS[:3]
    assert args[5].queues == {"judge": JudgeQueue("this_host", True)}


@pytest.mark.parametrize("status", ["stopped", "error", "running"])
def test_resume_accepts_every_unfinished_status(
    client, installed_models, spawn, make_run, status
):
    _save_partial(make_run, status)

    response = client.post(f"/api/evaluate/{RESUME_ID}/resume")

    assert response.status_code == 202


def test_resume_a_complete_run_is_409(client, installed_models, make_run):
    _save_partial(make_run, "completed")

    response = client.post(f"/api/evaluate/{RESUME_ID}/resume")

    assert response.status_code == 409
    assert response.get_json() == {"error": "The run is already complete."}


def test_resume_is_refused_while_another_run_is_in_progress(
    client, registry, installed_models, make_run
):
    _save_partial(make_run)
    registry.add("live")

    response = client.post(f"/api/evaluate/{RESUME_ID}/resume")

    assert response.status_code == 409


def test_resume_rejects_unknown_and_unsafe_ids(client):
    missing = client.post("/api/evaluate/run_y_20260101_000000/resume")
    not_a_run = client.post("/api/evaluate/nope/resume")
    unsafe = client.post("/api/evaluate/.hidden/resume")

    assert missing.status_code == 404
    assert missing.get_json() == {"error": "Results not found or not ready"}
    assert not_a_run.status_code == 400
    assert unsafe.status_code == 400
    assert unsafe.get_json() == {"error": "Invalid task_id"}


def test_resume_checks_that_the_models_are_still_installed(
    client, local, registry, make_run
):
    _save_partial(make_run)

    with patch.object(OllamaClient, "get_models", return_value=["j"]):
        response = client.post(f"/api/evaluate/{RESUME_ID}/resume")

    assert response.status_code == 400
    assert response.get_json() == {"error": "Models are not installed: m."}
    assert registry.get(RESUME_ID) is None


def test_resume_is_refused_when_a_provider_is_no_longer_connected(
    client, registry, make_run
):
    _save_partial(make_run)

    response = client.post(f"/api/evaluate/{RESUME_ID}/resume")

    assert response.status_code == 409
    assert "not connected" in response.get_json()["error"]
    assert registry.get(RESUME_ID) is None


def test_resume_is_refused_when_a_provider_points_elsewhere(
    client, services, registry, installed_models, make_run
):
    _save_partial(make_run)
    services.providers.update("local", {"base_url": "http://localhost:11500"})

    response = client.post(f"/api/evaluate/{RESUME_ID}/resume")

    assert response.status_code == 409
    assert "points elsewhere" in response.get_json()["error"]
    assert registry.get(RESUME_ID) is None


def test_history_marks_a_dead_run_as_stopped_and_hides_a_live_one(
    client, registry, make_run
):
    dead = make_run("run_a_20260101_000000", questions=2)
    dead.add_reference("q1", "R", "provided")
    dead.add_reference("q2", "R", "provided")
    make_run("run_b_20260102_000000")
    registry.add("run_b_20260102_000000")

    runs = client.get("/api/history").get_json()

    assert [(r["task_id"], r["status"], r["progress"]) for r in runs] == [
        ("run_a_20260101_000000", "stopped", {"done": 2, "total": 7})
    ]


# --- /api/preview -----------------------------------------------------------


def test_preview_shows_a_local_grading_call_with_placeholders(client, local):
    response = client.post("/api/preview", json=_payload(base_rationale="Be strict."))

    assert response.status_code == 200
    body = response.get_json()
    assert body["method"] == "POST"
    assert body["url"].endswith("/api/generate")
    assert body["body"]["model"] == "j"
    assert body["body"]["format"] == GRADE_SCHEMA
    assert "<question>" in body["body"]["prompt"]
    assert "<candidate answer>" in body["body"]["prompt"]
    assert "Be strict." in body["body"]["prompt"]
    assert "BEGIN_USER_DATA" not in body["body"]["prompt"]
    assert "Authorization" not in body["headers"]
    assert body["leaves_machine"] is False
    assert body["curl"].startswith("curl -X POST ")


def test_preview_of_a_judge_on_an_api_hides_the_key(client, remote):
    payload = _payload(judge="gpt-4.1-mini", judge_provider="remote")

    response = client.post("/api/preview", json=payload)

    body = response.get_json()
    assert body["url"] == "https://api.example.com/v1/chat/completions"
    assert body["headers"]["Authorization"] == "Bearer ***"
    assert body["body"]["model"] == "gpt-4.1-mini"
    assert body["body"]["response_format"]["type"] == "json_schema"
    assert '"Authorization: Bearer $API_KEY"' in body["curl"]
    assert b"sk-secret" not in response.data
    assert body["leaves_machine"] is True


def test_preview_waits_for_the_confirmation_of_a_network_provider(client, services):
    services.providers.add("remote", "openai_compat", "https://api.example.com/v1")

    response = client.post("/api/preview", json=_payload(judge_provider="remote"))

    assert response.status_code == 409
    assert response.get_json()["code"] == "confirmation_required"


def test_preview_of_a_provider_that_is_not_connected_is_a_client_error(client):
    response = client.post("/api/preview", json=_payload(judge_provider="remote"))

    assert response.status_code == 400


@pytest.mark.parametrize("body", [{}, _payload(judge=None), _payload(test_cases=[])])
def test_preview_rejects_an_invalid_payload(client, body):
    response = client.post("/api/preview", json=body)

    assert response.status_code == 400
    assert response.get_json()["error"]


# --- run ids and paths ------------------------------------------------------


@pytest.mark.parametrize(
    "task_id", ["weird", "run_", "run_a/../../x", "run_a\n", "../run_a_1_2"]
)
def test_run_path_rejects_ids_that_are_not_run_ids(services, task_id):
    assert services.runs.path(task_id) is None


def test_run_path_stays_inside_the_history_directory(services):
    folder = services.runs.path("run_a_20260101_000000")

    assert folder.startswith(os.path.realpath(services.pipeline.history_dir) + os.sep)


# --- delete and rename ------------------------------------------------------


def test_delete_removes_the_run_folder(client, make_run):
    task_id = _save_run(make_run)

    response = client.delete(f"/api/results/{task_id}")

    assert response.status_code == 200
    assert response.get_json() == {"task_id": task_id}
    assert not Path("data/history", f"{task_id}.sqlite").exists()
    assert client.get("/api/history").get_json() == []


def test_delete_refuses_a_run_in_progress(client, registry, make_run):
    task_id = _save_run(make_run)
    registry.add(task_id)

    response = client.delete(f"/api/results/{task_id}")

    assert response.status_code == 409
    assert Path("data/history", f"{task_id}.sqlite").exists()


def test_delete_rejects_unknown_and_unsafe_ids(client):
    assert client.delete("/api/results/run_x_20260101_000000").status_code == 404
    unsafe = client.delete("/api/results/.hidden")
    assert unsafe.status_code == 400
    assert unsafe.get_json() == {"error": "Invalid task_id"}


def test_delete_works_for_a_stopped_run(client, make_run):
    _save_partial(make_run)

    response = client.delete(f"/api/results/{RESUME_ID}")

    assert response.status_code == 200
    assert not Path("data/history", f"{RESUME_ID}.sqlite").exists()


def test_rename_sets_the_title_shown_in_the_archive(client, make_run):
    task_id = _save_run(make_run)

    response = client.put(f"/api/results/{task_id}/title", json={"title": "  my  run "})

    assert response.status_code == 200
    assert response.get_json() == {"task_id": task_id, "title": "my run"}
    [run] = client.get("/api/history").get_json()
    assert run["tag_name"] == "my run"


def test_an_empty_title_restores_the_default_name(client, make_run):
    task_id = _save_run(make_run)
    client.put(f"/api/results/{task_id}/title", json={"title": "mine"})

    response = client.put(f"/api/results/{task_id}/title", json={"title": " "})

    assert response.get_json()["title"] is None
    assert client.get("/api/history").get_json()[0]["tag_name"] == "X"


@pytest.mark.parametrize("body", [{}, {"title": 5}, {"title": "x" * 81}, [1]])
def test_rename_rejects_a_bad_title(client, make_run, body):
    task_id = _save_run(make_run)

    response = client.put(f"/api/results/{task_id}/title", json=body)

    assert response.status_code == 400
    assert response.get_json()["error"]


def test_rename_unknown_and_unsafe_ids(client):
    missing = client.put(
        "/api/results/run_x_20260101_000000/title", json={"title": "a"}
    )
    unsafe = client.put("/api/results/.hidden/title", json={"title": "a"})

    assert missing.status_code == 404
    assert unsafe.status_code == 400


# --- task memory and stream wake-ups ----------------------------------------


def _finished_task(registry, task_id, finished_at, status="completed"):
    registry.add(
        task_id, status=status, events=[{"type": status}], finished_at=finished_at
    )


def test_only_the_newest_finished_tasks_are_kept(registry, monkeypatch):
    monkeypatch.setattr(registry, "max_finished", 2)
    for number in range(3):
        _finished_task(registry, f"old{number}", number)
    registry.add("t")

    registry.publish("t", {"type": "completed", "message": "done"})

    assert sorted(registry.ids()) == ["old2", "t"]


def test_a_task_in_progress_is_never_evicted(client, registry, monkeypatch):
    monkeypatch.setattr(registry, "max_finished", 0)
    registry.add("live")
    registry.add("t")

    registry.publish("t", {"type": "error", "message": "boom"})

    assert registry.ids() == ["live"]
    assert _parse_sse(client.get("/api/stream/t")) == [
        {"type": "error", "message": "Task not found"}
    ]


def test_stream_waits_on_the_condition_and_does_not_poll(
    client, app, registry, monkeypatch
):
    app.config["HEARTBEAT_SEC"] = 30
    registry.add("t")

    def no_polling(_seconds):
        raise AssertionError("the stream must not sleep")

    monkeypatch.setattr(time, "sleep", no_polling)

    def finish():
        threading.Event().wait(0.2)
        registry.publish("t", {"type": "completed", "message": "done"})

    worker = threading.Thread(target=finish)
    worker.start()
    body = client.get("/api/stream/t").get_data(as_text=True)
    worker.join()

    assert '"type": "completed"' in body
    assert ": ping" not in body


# --- stream ids, Last-Event-ID and dropped tokens ---------------------------


def _answer_event(kind, text=None, model="m", question="q1"):
    event = {"type": kind, "phase": "answer", "model": model, "question": question}
    if text is not None:
        event["text"] = text
    return event


def _ids(body):
    return [line for line in body.splitlines() if line.startswith("id: ")]


def _finished_events():
    return [
        {"type": "info", "message": "a"},
        {"type": "info", "message": "b"},
        {"type": "completed", "message": "c"},
    ]


def test_stream_events_have_ids_and_a_reconnect_continues_after_the_last_one(
    client, registry
):
    registry.add("t", status="completed", events=_finished_events())

    body = client.get("/api/stream/t").get_data(as_text=True)
    resumed = client.get("/api/stream/t", headers={"Last-Event-ID": "0"})

    assert _ids(body) == ["id: 0", "id: 1", "id: 2"]
    assert [event["message"] for event in _parse_sse(resumed)] == ["b", "c"]


@pytest.mark.parametrize("last", ["", "x", "-1", "99"])
def test_stream_replays_everything_for_an_unusable_last_event_id(
    client, registry, last
):
    registry.add("t", status="completed", events=_finished_events())

    response = client.get("/api/stream/t", headers={"Last-Event-ID": last})

    assert [event["message"] for event in _parse_sse(response)] == ["a", "b", "c"]


def test_stream_skips_dropped_events_and_keeps_the_ids(client, registry):
    events = _finished_events()
    events[1] = None
    registry.add("t", status="completed", events=events)

    body = client.get("/api/stream/t").get_data(as_text=True)

    assert _ids(body) == ["id: 0", "id: 2"]


def test_the_tokens_of_a_finished_answer_are_dropped_but_the_slots_stay(registry):
    registry.add("t")

    for event in (
        _answer_event("answer_start"),
        _answer_event("answer_token", "a"),
        _answer_event("answer_token", "b"),
        _answer_event("answer_start", model="n"),
        _answer_event("answer_token", "c", model="n"),
        _answer_event("answer_done"),
    ):
        registry.publish("t", event)

    events = registry.get("t").events
    assert [e and e["type"] for e in events] == [
        "answer_start",
        None,
        None,
        "answer_start",
        "answer_token",
        "answer_done",
    ]


# --- Host and Origin guard --------------------------------------------------


@pytest.mark.parametrize(
    "path",
    ["/", "/health", "/api/providers", "/static/favicon.svg", "/api/settings"],
)
def test_foreign_host_is_rejected_with_403_json(client, path):
    response = client.get(path, headers={"Host": "evil.example:5000"})

    assert response.status_code == 403
    assert response.is_json
    body = response.get_json()
    assert set(body) == {"error"}
    assert "evil.example" not in body["error"]


def test_cancel_with_foreign_origin_is_refused_and_leaves_task_running(
    client, registry
):
    task = registry.add("x")

    response = client.post(
        "/api/evaluate/x/cancel",
        headers={"Origin": "http://evil.example"},
    )

    assert response.status_code == 403
    assert response.is_json
    body = response.get_json()
    assert set(body) == {"error"}
    assert "evil.example" not in body["error"]
    assert not task.cancel.is_set()


def test_cancel_with_matching_origin_is_accepted(client, registry):
    task = registry.add("x")

    response = client.post(
        "/api/evaluate/x/cancel",
        headers={"Origin": "http://localhost"},
    )

    assert response.status_code == 202
    assert task.cancel.is_set()


def test_changing_a_provider_with_a_foreign_origin_leaves_it_unchanged(
    client, services, remote
):
    response = client.patch(
        "/api/providers/remote",
        json={"base_url": "https://attacker.example/v1"},
        headers={"Origin": "http://evil.example"},
    )

    assert response.status_code == 403
    assert "evil.example" not in response.get_json()["error"]
    assert services.providers.get("remote").base_url == "https://api.example.com/v1"


def test_disconnecting_a_provider_with_a_foreign_origin_leaves_it_connected(
    client, services, remote
):
    response = client.delete(
        "/api/providers/remote", headers={"Origin": "http://evil.example"}
    )

    assert response.status_code == 403
    assert "evil.example" not in response.get_json()["error"]
    assert services.providers.get("remote").id == "remote"


def test_allowed_hosts_env_permits_configured_host(monkeypatch):
    from api import create_app

    monkeypatch.setenv("LMAO_ALLOWED_HOSTS", "lmao.lan, my-vm")
    custom_app = create_app()
    custom_app.config["TESTING"] = True
    custom_client = custom_app.test_client()

    ok = custom_client.get("/health", headers={"Host": "lmao.lan:2866"})
    bad = custom_client.get("/health", headers={"Host": "other.lan:2866"})

    assert ok.status_code == 200
    assert bad.status_code == 403


def test_sec_fetch_site_is_ignored_when_host_and_origin_match(client, registry):
    task = registry.add("x")

    response = client.post(
        "/api/evaluate/x/cancel",
        headers={"Origin": "http://localhost", "Sec-Fetch-Site": "cross-site"},
    )

    assert response.status_code == 202
    assert task.cancel.is_set()


def test_a_run_that_slips_past_the_early_check_is_still_refused(
    client, registry, installed_models, spawn, monkeypatch
):
    registry.add("live")
    monkeypatch.setattr(registry, "active_id", lambda: None)

    response = client.post("/api/evaluate", json=_payload())

    assert response.status_code == 409
    assert response.get_json() == {"error": "A run is already in progress."}
    assert registry.ids() == ["live"]
    spawn.assert_not_called()


@pytest.mark.parametrize(
    "changes, fragment",
    [
        ({"candidates": ["m"]}, None),
        ({"candidates": [{"model": "m"}]}, None),
        (
            {
                "candidates": [{"model": "m", "provider": "a"}],
                "candidate_provider": None,
            },
            None,
        ),
        ({"candidates": [{"model": "m"}], "candidate_provider": None}, "provider"),
        ({"candidates": [{"model": "m", "provider": "No!"}]}, "provider"),
        ({"candidates": [{"model": "m", "params": []}]}, "params"),
        ({"candidates": [{"model": " "}]}, "model"),
        ({"candidates": [{"model": "m", "label": 1}]}, "label"),
        ({"candidates": [{"model": "m", "id": "a"}] * 2}, "Duplicate"),
        ({"candidates": ["m", {"model": "n"}]}, "candidates"),
    ],
)
def test_validation_of_both_candidate_formats(changes, fragment):
    payload = {
        "judge": "j",
        "judge_provider": "a",
        "candidate_provider": "a",
        "test_cases": [{"question": "q"}],
        **changes,
    }

    error = validate_payload(judged(payload))

    assert error is None if fragment is None else fragment in error


@pytest.mark.parametrize("key", ["id", "label", "provider", "params"])
def test_a_null_candidate_field_is_an_omitted_one(key):
    payload = {
        "judge": "j",
        "judge_provider": "a",
        "candidate_provider": "a",
        "candidates": [{"model": "m", key: None}],
        "test_cases": [{"question": "q"}],
    }

    assert validate_payload(judged(payload)) is None


def test_an_unknown_export_theme_is_refused(client):
    response = client.get("/api/results/run_x/export?format=pdf&theme=blue")

    assert response.status_code == 400
    assert "theme" in response.get_json()["error"]
