"""
Unit tests for the store of a run. Every test runs in a temporary directory.
"""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from core.host import host_label
from core.project import parse_project, to_text
from core.scoring import thresholds
from core.snapshot import build_snapshot
from core.store import (
    KIND_ANSWER,
    KIND_GRADE,
    KIND_REFERENCE,
    CallRecord,
    Store,
    StoreError,
    total_steps,
)

RUN_ID = "run_x_20260101_000000"
HEADER = {"type": "lmao", "format": 2}
PROVIDER = {"type": "provider", "id": "local", "kind": "ollama"}
JUDGE = {"type": "judge", "provider": "local", "model": "j"}
JUDGING = {"type": "judging", "reference": "judge", "summary": "judge"}


def _project(questions=2, candidates=("a", "b"), extra=()):
    records = [
        HEADER,
        PROVIDER,
        JUDGE,
        JUDGING,
        *(
            {"type": "candidate", "id": f"c{i}", "provider": "local", "model": model}
            for i, model in enumerate(candidates, 1)
        ),
        *(
            {"type": "question", "id": f"q{i}", "question": f"Q{i}"}
            for i in range(1, questions + 1)
        ),
        *extra,
    ]
    return parse_project("\n".join(json.dumps(r) for r in records) + "\n")


def _create(folder, project=None, **kwargs):
    return Store.create(
        str(folder),
        project or _project(),
        run_id=RUN_ID,
        mode=kwargs.pop("mode", "local"),
        durable=False,
        **kwargs,
    )


@pytest.fixture
def store(tmp_path):
    opened = _create(tmp_path / "run")
    yield opened
    opened.close()


def _call(model="a", **overrides):
    values = {
        "load_sec": 0.2,
        "eval_sec": 0.5,
        "total_sec": 1.0,
        "prompt_tokens": 10,
        "output_tokens": 100,
        "tokens_per_second": 200.0,
    }
    values.update(overrides)
    return CallRecord("local", model, **values)


def _answer(
    store, question, candidate, model, *, text="4", status="ok", error=None, call=None
):
    call_id = store.add_call(KIND_ANSWER, call or _call(model))
    return store.add_answer(
        question,
        candidate,
        status=status,
        text=text,
        done_reason="" if status == "generation_error" else "stop",
        error=error,
        truncated=status == "truncated",
        call_id=call_id,
        input_sha256="x",
    )


def _grade(
    store,
    answer_id,
    *,
    status="ok",
    category="perfect",
    score=90,
    comment="fine",
    error=None,
):
    call_id = store.add_call(KIND_GRADE, _call("j"))
    return store.add_grade(
        answer_id,
        "judge",
        status=status,
        category=category,
        score=score,
        comment=comment,
        error=error,
        call_id=call_id,
    )


# --- create and open --------------------------------------------------------


def test_create_writes_one_file_that_holds_the_project(tmp_path):
    project = _project()
    text = to_text(project) + "\n"  # kept byte for byte, also the blank line
    path = tmp_path / "history" / "run.sqlite"

    store = _create(path, project, text=text, lmao_version="3.2.0")
    state = store.status()
    store.close()

    assert [p.name for p in path.parent.iterdir()] == ["run.sqlite"]
    assert (state["definition"], state["title"]) == (text, None)
    assert (state["run_id"], state["mode"], state["status"]) == (
        RUN_ID,
        "local",
        "running",
    )
    assert state["total_steps"] == total_steps(project) == 11
    assert (state["lmao_version"], state["error"], state["finished_at"]) == (
        "3.2.0",
        None,
        None,
    )
    store.close()


def test_open_reads_the_same_project_and_the_same_rows(tmp_path):
    store = _create(tmp_path / "run")
    store.add_reference("q1", "Four.", "provided")
    store.close()

    again = Store.open(str(tmp_path / "run"))

    assert again.project == _project()
    assert again.finished_steps() == {"reference:j:q1"}
    again.close()


def test_a_run_cannot_be_created_twice_or_with_a_wrong_text(tmp_path):
    store = _create(tmp_path / "run")
    store.close()

    with pytest.raises(StoreError, match="already holds a run"):
        _create(tmp_path / "run")
    with pytest.raises(StoreError, match="not the project"):
        _create(tmp_path / "other", text=to_text(_project(questions=3)))
    with pytest.raises(StoreError, match="not valid"):
        _create(tmp_path / "third", text="nonsense")
    with pytest.raises(ValueError):
        _create(tmp_path / "fourth", mode="remote")


def test_a_file_that_is_not_a_run_is_refused(tmp_path):
    bad = tmp_path / "run.sqlite"
    bad.write_bytes(b"this is not a database" * 50)

    with pytest.raises(StoreError, match="does not hold a run"):
        Store.open(str(tmp_path / "missing.sqlite"))
    with pytest.raises(StoreError, match="cannot read"):
        Store.open(str(bad))


def test_a_run_of_another_format_is_refused(tmp_path):
    _create(tmp_path / "run").close()
    database = sqlite3.connect(tmp_path / "run")
    database.execute("PRAGMA user_version = 5")
    database.commit()
    database.close()

    with pytest.raises(StoreError, match="unsupported run format 5"):
        Store.open(str(tmp_path / "run"))


def test_the_format_has_hosts_and_resets_tables(tmp_path):
    store = _create(tmp_path / "run")
    store.close()
    database = sqlite3.connect(tmp_path / "run")
    tables = {
        row[0]
        for row in database.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    call_cols = {row[1] for row in database.execute("PRAGMA table_info(calls)")}
    database.close()

    assert {"hosts", "resets"}.issubset(tables)
    assert "host_id" in call_cols


def test_the_name_of_a_run_is_kept_in_the_file(store):
    assert store.status()["title"] is None

    store.set_title("mine")
    assert store.status()["title"] == "mine"
    store.set_title("")

    assert store.status()["title"] is None


def test_the_state_of_the_run_is_set_and_cleared(store):
    store.set_status("stopped")
    assert store.status()["status"] == "stopped"
    assert store.status()["finished_at"]

    store.set_status("error", error="boom", finished_at="2026-01-01T12:00:00")
    assert (store.status()["error"], store.status()["finished_at"]) == (
        "boom",
        "2026-01-01T12:00:00",
    )

    store.set_status("running")
    assert (store.status()["error"], store.status()["finished_at"]) == (None, None)
    with pytest.raises(ValueError):
        store.set_status("paused")


# --- steps ------------------------------------------------------------------


def test_a_step_is_finished_when_its_row_exists(store):
    reference_call = store.add_call(KIND_REFERENCE, _call("j"))
    store.add_reference("q1", "Four.", "generated", call_id=reference_call)
    assert store.finished_steps() == {"reference:j:q1"}

    first = _answer(store, "q1", "c1", "a")
    assert store.finished_steps() == {"reference:j:q1", "answer:a:q1"}

    _grade(store, first)
    failed = _answer(
        store,
        "q1",
        "c2",
        "b",
        text="",
        status="generation_error",
        error="oom",
        call=CallRecord("local", "b", outcome="error", error="oom"),
    )
    assert failed
    store.add_analysis({"models": [], "recommendation": {}, "text": "x"})

    assert store.finished_steps() == {
        "reference:j:q1",
        "answer:a:q1",
        "grading:a:q1",
        "answer:b:q1",
        "grading:b:q1",  # nothing to grade after a failed answer
        "summary:j:",
    }
    assert store.done_count() == len(store.finished_steps()) == 6


def test_a_new_answer_replaces_the_old_one_and_its_grade(store):
    first = _answer(store, "q1", "c1", "a")
    _grade(store, first)
    assert "grading:a:q1" in store.finished_steps()

    second = _answer(store, "q1", "c1", "a", text="four")

    steps = store.finished_steps()
    assert "answer:a:q1" in steps
    assert "grading:a:q1" not in steps
    entry = build_snapshot(store)["questions_results"][0]["results"][0]
    assert (entry["answer_id"], entry["answer"], entry["score"]) == (
        second,
        "four",
        None,
    )


def test_rows_of_unknown_things_are_refused(store):
    with pytest.raises(StoreError, match="unknown question"):
        store.add_reference("q9", "x", "generated")
    with pytest.raises(StoreError, match="unknown candidate"):
        _answer(store, "q1", "c9", "a")
    with pytest.raises(StoreError, match="unknown answer"):
        _grade(store, "nope")
    with pytest.raises(ValueError, match="unknown model field"):
        store.upsert_model("local", "a", colour="red")


# --- snapshot ---------------------------------------------------------------


def test_the_snapshot_assembles_answers_grades_and_timings(store):
    store.add_reference(
        "q1", "Four.", "generated", call_id=store.add_call(KIND_REFERENCE, _call("j"))
    )
    store.add_reference("q2", None, "none")
    a1 = _answer(store, "q1", "c1", "a")
    _grade(store, a1)
    _answer(store, "q2", "c1", "a", status="truncated")
    _answer(
        store,
        "q1",
        "c2",
        "b",
        text="",
        status="generation_error",
        error="oom",
        call=CallRecord("local", "b", outcome="error", error="oom"),
    )
    b2 = _answer(store, "q2", "c2", "b")
    _grade(
        store,
        b2,
        status="judge_error",
        category=None,
        score=None,
        comment="",
        error="bad json",
    )
    store.set_runtime("local", "ollama", "0.21.0")

    data = build_snapshot(store)

    assert data["schema_version"] == 9
    assert data["task_id"] == RUN_ID
    assert (data["judge_model"], data["judge_provider"], data["mode"]) == (
        "j",
        "local",
        "local",
    )
    assert data["judge_is_candidate"] is False
    assert data["candidates"] == ["a", "b"]
    assert data["thresholds"] == thresholds()
    assert data["progress"] == {"done": 9, "total": 11}
    assert "finished_steps" not in data
    assert data["run"]["providers"] == [
        {
            "id": "local",
            "kind": "ollama",
            "exposure": None,
            "can_unload": True,
            "runtime": {"name": "ollama", "version": "0.21.0"},
        }
    ]
    assert data["settings"] == {"judge": {}, "candidates": {"a": {}, "b": {}}}

    first, second = data["questions_results"]
    assert first["reference"] == {"text": "Four.", "source": "generated"}
    assert first["no_reference"] is False
    assert second["reference"] == {"text": None, "source": "none"}
    assert second["no_reference"] is True

    assert first["results"][0] == {
        "model_name": "a",
        "candidate_id": "c1",
        "provider": "local",
        "answer_id": a1,
        "answer": "4",
        "status": "ok",
        "category": "perfect",
        "score": 90,
        "comment": "fine",
        "truncated": False,
        "done_reason": "stop",
        "error": None,
        "tps": 200.0,
        "cps": 2.0,
        "time_sec": 0.8,
        "tokens": 100,
        "chars": 1,
        "load_time_sec": 0.2,
        "eval_time_sec": 0.5,
        "total_time_sec": 1.0,
        "judge_provider": "local",
        "judge_model": "j",
        "disagreement": False,
        "human_score": None,
        "judgments": [
            {
                "judge": "judge",
                "judge_provider": "local",
                "judge_model": "j",
                "status": "ok",
                "category": "perfect",
                "score": 90,
                "comment": "fine",
                "error": None,
            }
        ],
    }
    failed = first["results"][1]
    assert (failed["status"], failed["error"], failed["answer"]) == (
        "generation_error",
        "oom",
        "",
    )
    assert (failed["tps"], failed["cps"], failed["chars"]) == (None, None, None)
    assert failed["judge_model"] is None
    cut, judged = second["results"]
    assert (cut["status"], cut["truncated"], cut["score"]) == ("truncated", True, None)
    assert (judged["status"], judged["error"], judged["score"]) == (
        "judge_error",
        "bad json",
        None,
    )
    assert judged["judge_model"] == "j"

    assert data["metrics"]["a"] == {
        "total_time_sec": 2.0,
        "load_time_sec": 0.4,
        "eval_time_sec": 1.0,
        "tokens_generated": 200,
        "tokens_per_second": 200.0,
    }
    assert data["metrics"]["b"]["total_time_sec"] == 1.0
    assert json.dumps(data)  # plain data all the way down


def test_without_a_stored_analysis_the_summary_is_computed_from_the_grades(store):
    store.add_reference("q1", "Four.", "provided")
    _grade(store, _answer(store, "q1", "c1", "a"))

    summary = build_snapshot(store)["summary"]

    assert [m["model"] for m in summary["models"]] == ["a", "b"]
    assert summary["models"][0]["mean"] == 90
    assert summary["recommendation"] == {
        "model": "a",
        "rule": "fastest_above_threshold",
        "confidence": "low",
    }
    assert summary["text"] == ""


def test_a_stored_analysis_is_what_the_snapshot_shows(store):
    final = {
        "models": [],
        "recommendation": {"model": None, "rule": "none_graded", "confidence": "low"},
        "text": "## Done",
    }
    store.add_analysis(final)

    assert build_snapshot(store)["summary"] == final


def test_the_project_scoring_decides_what_passes(tmp_path):
    project = _project(extra=[{"type": "scoring", "pass_min_score": 95}])
    store = _create(tmp_path / "run", project)
    store.add_reference("q1", "Four.", "provided")
    _grade(store, _answer(store, "q1", "c1", "a"), score=90)

    stats = build_snapshot(store)["summary"]["models"][0]

    assert (stats["pass_rate"], stats["fails"]) == (0.0, 1)
    assert build_snapshot(store)["thresholds"]["pass_min_score"] == 95
    store.close()


def test_what_is_known_about_a_model_is_kept_and_reaches_the_summary(store):
    store.upsert_model("local", "a", size_bytes=2_000_000_000, quantization="Q4_K_M")
    store.upsert_model(
        "local", "a", memory_bytes=3_000_000_000, vram_bytes=2_000_000_000
    )

    stats = build_snapshot(store)["summary"]["models"][0]

    assert (stats["size_bytes"], stats["memory_bytes"], stats["vram_bytes"]) == (
        2_000_000_000,
        3_000_000_000,
        2_000_000_000,
    )
    assert stats["score_per_gb"] is None  # nothing graded yet


@pytest.mark.parametrize(
    "candidates, judge_provider, expected",
    [
        (("j", "a"), "local", True),
        (("a", "b"), "local", False),
        (("j", "a"), "api", False),  # the judge lives at an API: not a local model
    ],
)
def test_the_judge_is_a_candidate_only_when_it_is_a_local_model(
    tmp_path, candidates, judge_provider, expected
):
    api = {
        "type": "provider",
        "id": "api",
        "kind": "openai_compat",
        "base_url": "https://api.example.com/v1",
    }
    project = _project(candidates=candidates, extra=[api])
    project = parse_project(
        to_text(project).replace(
            '"provider": "local", "model": "j"',
            f'"provider": "{judge_provider}", "model": "j"',
            1,
        )
    )
    store = _create(tmp_path / "run", project)

    assert build_snapshot(store)["judge_is_candidate"] is expected
    store.close()


def test_call_records_are_built_from_provider_results():
    ok = CallRecord.from_result(
        "local",
        "m",
        {
            "success": True,
            "prompt_eval_count": 7,
            "metrics": {
                "load_time_sec": 0.1,
                "eval_time_sec": 0.4,
                "total_time_sec": 0.9,
                "tokens_generated": 20,
                "tokens_per_second": 50.0,
            },
        },
        attempt=2,
        params={"seed": 1},
        concurrency=1,
    )
    failed = CallRecord.from_result("local", "m", {"success": False, "error": "boom"})

    assert (ok.outcome, ok.attempt, ok.prompt_tokens, ok.output_tokens) == (
        "ok",
        2,
        7,
        20,
    )
    assert (ok.load_sec, ok.eval_sec, ok.total_sec) == (0.1, 0.4, 0.9)
    assert (ok.params, ok.concurrency) == ({"seed": 1}, 1)
    assert (failed.outcome, failed.error, failed.total_sec) == ("error", "boom", None)


# --- readers, threads and size ----------------------------------------------


def test_a_reader_sees_what_the_writer_committed_and_cannot_write(store):
    reader = Store.open(store.path, readonly=True)

    store.add_reference("q1", "Four.", "provided")

    assert reader.finished_steps() == {"reference:j:q1"}
    with pytest.raises(sqlite3.OperationalError):
        reader.add_reference("q2", "x", "provided")
    reader.close()


def test_threads_can_write_to_one_run_at_the_same_time(tmp_path):
    store = _create(tmp_path / "run", _project(questions=40))
    slots = [(f"q{q}", f"c{c}", "ab"[c - 1]) for q in range(1, 41) for c in (1, 2)]

    def write(slot):
        question, candidate, model = slot
        _grade(store, _answer(store, question, candidate, model))

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(write, slots))

    assert store.done_count() == len(store.finished_steps()) == 160
    store.close()


def test_a_run_of_thousands_of_answers_assembles(tmp_path):
    models = tuple(f"m{i}" for i in range(40))
    project = _project(questions=60, candidates=models)
    store = _create(tmp_path / "run", project)

    for question in range(1, 61):
        for index, model in enumerate(models, 1):
            _grade(store, _answer(store, f"q{question}", f"c{index}", model))

    data = build_snapshot(store)

    assert sum(len(q["results"]) for q in data["questions_results"]) == 2400
    assert data["progress"] == {"done": 4800, "total": total_steps(project)}
    assert len(data["summary"]["models"]) == 40
    assert len(store.finished_steps()) == 4800
    store.close()


def test_footprints_name_every_candidate(store):
    store.upsert_model("local", "a", size_bytes=1, memory_bytes=3, vram_bytes=2)

    assert store.footprints() == {
        "a": {"size_bytes": 1, "memory_bytes": 3, "vram_bytes": 2},
        "b": {"size_bytes": None, "memory_bytes": None, "vram_bytes": None},
    }


def test_pending_readers_reflect_partial_regenerated_and_error_rows(tmp_path):
    store = _create(tmp_path / "run", _project(questions=2, candidates=("a", "b")))
    store.add_reference("q1", "Four.", "generated")

    assert [q.id for q in store.pending_references()] == ["q2"]
    assert [q.id for q in store.pending_answers("c1")] == ["q1", "q2"]

    a1 = _answer(store, "q1", "c1", "a")
    _answer(
        store,
        "q1",
        "c2",
        "b",
        text="",
        status="generation_error",
        error="oom",
        call=CallRecord("local", "b", outcome="error", error="oom"),
    )
    assert [q.id for q in store.pending_answers("c1")] == ["q2"]
    assert [g["answer_id"] for g in store.pending_grades()] == [a1]

    _grade(store, a1, status="ok", category="perfect", score=95, comment="good")
    assert list(store.pending_grades()) == []

    # Regenerating an answer makes its old grade stop counting.
    a1_new = _answer(store, "q1", "c1", "a")
    assert [g["answer_id"] for g in store.pending_grades()] == [a1_new]
    store.close()


def test_grading_input_returns_latest_reference_and_answer(tmp_path):
    store = _create(tmp_path / "run", _project(questions=1, candidates=("a",)))
    store.add_reference("q1", "Old ref", "generated")
    store.add_reference("q1", "New ref", "generated")
    aid = _answer(store, "q1", "c1", "a", text="My answer", status="truncated")

    got = store.grading_input(aid)

    assert got == {
        "answer_id": aid,
        "question_id": "q1",
        "candidate_id": "c1",
        "status": "truncated",
        "question": "Q1",
        "specific_rationale": "",
        "reference": "New ref",
        "answer": "My answer",
        "truncated": True,
    }
    with pytest.raises(StoreError, match="unknown answer"):
        store.grading_input("missing")
    store.close()


def test_scoring_rows_match_summarize_questions(tmp_path):
    from core.scoring import summarize_questions, summarize_rows

    store = _create(tmp_path / "run", _project(questions=2, candidates=("a", "b")))
    store.add_reference("q1", "Four.", "generated")
    store.add_reference("q2", None, "none")
    a1 = _answer(store, "q1", "c1", "a", text="Four")
    _grade(store, a1, status="ok", category="perfect", score=95, comment="great")
    a2 = _answer(store, "q2", "c1", "a", text="No ref")
    _grade(store, a2, status="ok", category="acceptable", score=80, comment="ok")
    _answer(
        store,
        "q1",
        "c2",
        "b",
        text="",
        status="generation_error",
        error="oom",
        call=CallRecord("local", "b", outcome="error", error="oom"),
    )
    b2 = _answer(store, "q2", "c2", "b", text="err")
    _grade(
        store,
        b2,
        status="judge_error",
        category=None,
        score=None,
        comment="",
        error="bad json",
    )

    snap = build_snapshot(store)
    labels = snap["candidates"]
    footprints = store.footprints()
    limits = store.project.scoring.as_dict()
    via_snapshot = summarize_questions(
        snap["questions_results"], labels, footprints, limits
    )
    import inspect

    stream = store.scoring_rows()
    assert inspect.isgenerator(stream)
    via_rows = summarize_rows(stream, labels, footprints, limits)

    assert via_rows == via_snapshot
    store.close()


def test_paged_pending_grades_sees_every_row_once_while_writing(tmp_path, monkeypatch):
    import core.store as store_mod

    monkeypatch.setattr(store_mod, "_PAGE_SIZE", 3)
    store = _create(tmp_path / "run", _project(questions=10, candidates=("a",)))
    expected = [_answer(store, f"q{i}", "c1", "a") for i in range(1, 8)]

    seen = []

    def writer():
        for i in range(8, 11):
            expected.append(_answer(store, f"q{i}", "c1", "a"))

    import threading

    thread = None
    for idx, item in enumerate(store.pending_grades()):
        seen.append(item["answer_id"])
        if idx == 2:
            thread = threading.Thread(target=writer)
            thread.start()
            thread.join()

    assert len(seen) == len(set(seen)) == 10
    assert set(seen) == set(expected)
    store.close()


def test_a_provider_records_where_it_is_and_whether_it_can_unload(tmp_path):
    store = _create(tmp_path / "run", exposures={"local": "host"})

    [provider] = build_snapshot(store)["run"]["providers"]

    assert (provider["exposure"], provider["can_unload"]) == ("host", True)
    store.close()


def test_the_warnings_of_the_servers_are_kept_and_replaced(store):
    assert build_snapshot(store)["run"]["warnings"] == []

    store.set_warnings(["local: a", "local: b"])
    assert build_snapshot(store)["run"]["warnings"] == ["local: a", "local: b"]

    store.set_warnings([])
    assert build_snapshot(store)["run"]["warnings"] == []


def test_a_failed_run_says_why_and_a_resumed_one_forgets_it(store):
    store.set_status("error", error="boom", error_kind="unload_failed")
    assert build_snapshot(store)["error_kind"] == "unload_failed"

    store.set_status("running")
    assert build_snapshot(store)["error_kind"] is None
    with pytest.raises(sqlite3.IntegrityError):
        store.set_status("error", error="x", error_kind="nope")


def test_what_the_server_tells_about_a_model_is_kept_in_the_run(store):
    store.upsert_model(
        "local", "a", quantization="Q4_K - Medium", size_bytes=5, n_ctx=2048
    )
    store.upsert_model("local", "a", n_ctx=None)  # None keeps what is known

    [model] = build_snapshot(store)["run"]["models"]

    assert model == {
        "provider": "local",
        "model": "a",
        "digest": None,
        "quantization": "Q4_K - Medium",
        "size_bytes": 5,
        "memory_bytes": None,
        "vram_bytes": None,
        "n_ctx": 2048,
    }


def test_every_call_records_the_host_that_made_it(tmp_path, monkeypatch):
    store = _create(tmp_path / "hosts")

    monkeypatch.setenv("LMAO_HOST_LABEL", "bench-a")
    store.add_call("answer", CallRecord("local", "m"))
    monkeypatch.setenv("LMAO_HOST_LABEL", "bench-b")
    store.add_call("answer", CallRecord("local", "m"))
    store.add_call("answer", CallRecord("local", "m"))

    assert build_snapshot(store)["run"]["hosts"] == ["bench-a", "bench-b"]


def test_the_host_label_falls_back_to_the_network_name(monkeypatch):
    monkeypatch.delenv("LMAO_HOST_LABEL", raising=False)
    monkeypatch.setattr("platform.node", lambda: "box")

    assert host_label() == "box"
