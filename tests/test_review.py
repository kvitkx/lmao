"""
The blind control sample: its size, its queue and how a human score counts.
"""

import dataclasses
import json

import pytest

from core.edits import with_candidates
from core.project import HumanReview, ProjectError, parse_project, to_text
from core.runner import _finalize_status, _legacy_to_v1
from core.scoring import combine_grades, summarize_model
from core.snapshot import build_snapshot
from core.store import Store, StoreError

RECORDS = [
    {"type": "lmao", "format": 2},
    {"type": "provider", "id": "local", "kind": "ollama"},
    {"type": "judge", "provider": "local", "model": "j"},
    {"type": "candidate", "id": "c1", "provider": "local", "model": "a"},
    {"type": "candidate", "id": "c2", "provider": "local", "model": "b"},
    *({"type": "question", "id": f"q{i}", "question": "Q"} for i in range(1, 5)),
]


def _project(**human):
    records = [*RECORDS, {"type": "human", "percent": 50, **human}]
    return parse_project("\n".join(json.dumps(r) for r in records) + "\n")


def _answer(store, candidate, question, status="ok"):
    return store.add_answer(
        question,
        candidate,
        status=status,
        text="" if status == "generation_error" else f"{candidate}-{question}",
        done_reason="stop",
        error="oom" if status == "generation_error" else None,
        truncated=status == "truncated",
        call_id=None,
        input_sha256="",
    )


def _grade(store, answer_id, score):
    store.add_grade(
        answer_id,
        "judge",
        status="ok",
        category="acceptable",
        score=score,
        comment="",
        error=None,
        call_id=None,
    )


@pytest.fixture
def store(tmp_path):
    opened = Store.create(
        str(tmp_path / "run"), _project(), run_id="r1", mode="local", durable=False
    )
    for question in opened.project.questions:
        opened.add_reference(question.id, "ref", "generated", None)
        for candidate in opened.project.candidates:
            _grade(opened, _answer(opened, candidate.id, question.id), 80)
    yield opened
    opened.close()


@pytest.mark.parametrize(
    "percent, questions, size",
    [(7, 100, 7), (4.5, 100, 5), (1, 3, 1), (100, 3, 3), (50, 5, 3)],
)
def test_the_sample_size_rounds_up_to_whole_questions(percent, questions, size):
    assert HumanReview(percent).sample_size(questions) == size


@pytest.mark.parametrize(
    "record",
    [{"percent": 0}, {"percent": 101}, {"percent": True}, {"percent": 5, "mode": "x"}],
)
def test_a_bad_human_record_is_refused(record):
    with pytest.raises(ProjectError):
        _project(**record)


def test_the_human_record_round_trips():
    project = _project(mode="equal_judge")

    assert project.human == HumanReview(50, "equal_judge")
    assert parse_project(to_text(project)) == project


def test_the_sample_covers_every_candidate_and_tells_none_apart(store):
    assert store.review_progress() == {
        "total": 4,
        "graded": 0,
        "skipped": 0,
        "pending": 4,
    }
    item = store.next_review_item()

    assert set(item) == {
        "position",
        "question_id",
        "question",
        "reference",
        "answer",
        "truncated",
        "score_cap",
    }


def test_grading_and_skipping_empty_the_queue(store):
    first = store.next_review_item()["position"]
    store.add_human_grade(first, 30)
    store.add_human_grade(store.next_review_item()["position"], None)
    assert store.review_progress()["pending"] == 2

    store.skip_reviews()

    assert store.review_progress() == {
        "total": 4,
        "graded": 1,
        "skipped": 3,
        "pending": 0,
    }
    assert store.next_review_item() is None


@pytest.mark.parametrize("score", [-1, 101, 50.5, True])
def test_a_score_outside_the_scale_is_refused(store, score):
    with pytest.raises(StoreError, match="0 to 100"):
        store.add_human_grade(store.next_review_item()["position"], score)


def test_a_new_answer_drops_the_human_grade_but_a_judge_regrade_keeps_it(store):
    store.add_human_grade(store.next_review_item()["position"], 30)
    sampled = build_snapshot(store)["human"]["question_ids"]
    graded = next(
        (q["id"], entry)
        for q in build_snapshot(store)["questions_results"]
        for entry in q["results"]
        if entry["human_score"] == 30
    )
    question, entry = graded
    assert question in sampled

    store.reset("grade", question, entry["candidate_id"], reason="test")
    assert store.review_progress()["graded"] == 1

    store.reset("answer", question, entry["candidate_id"], reason="test")
    _answer(store, entry["candidate_id"], question)
    assert store.review_progress()["graded"] == 0


def test_a_new_reference_drops_the_human_grade(store):
    item = store.next_review_item()
    store.add_human_grade(item["position"], 30)

    store.add_reference(item["question_id"], "other", "generated", None)

    assert store.review_progress()["graded"] == 0


def test_an_added_candidate_joins_the_sampled_questions(store):
    before = build_snapshot(store)["human"]["question_ids"]

    store.change_candidates(with_candidates(store.project, ["c"], set()))
    added = store.project.candidates[-1].id
    for question in store.project.questions:
        _answer(store, added, question.id)

    assert build_snapshot(store)["human"]["question_ids"] == before
    assert store.review_progress()["total"] == 6


@pytest.mark.parametrize("mode, score", [("override", 20), ("equal_judge", 50)])
def test_the_mode_decides_how_the_human_counts(mode, score):
    judged = {"status": "ok", "score": 80, "category": "acceptable"}

    verdict = combine_grades([judged], 20, mode)

    assert (verdict.score, verdict.disagreement) == (score, True)


@pytest.mark.parametrize("capped, passed", [(True, 0), (False, 1)])
def test_only_an_overriding_human_lifts_the_truncation_cap(capped, passed):
    entry = {
        "status": "truncated",
        "score": 95,
        "capped": capped,
        "no_reference": False,
        "tps": None,
        "cps": None,
        "time_sec": None,
    }

    assert summarize_model("m", [entry])["pass_rate"] == passed


def test_without_a_judge_only_sampled_failures_count(tmp_path):
    project = dataclasses.replace(_project(), judges=())
    store = Store.create(
        str(tmp_path / "run"), project, run_id="r2", mode="local", durable=False
    )
    for question in project.questions:
        for candidate in project.candidates:
            _answer(store, candidate.id, question.id, "generation_error")

    models = build_snapshot(store)["summary"]["models"]

    assert [(m["n"], m["errors"]) for m in models] == [(2, 4), (2, 4)]
    store.close()


def test_the_headless_runner_reports_a_waiting_run(store):
    store.set_status("awaiting_review")
    events = []

    result = _finalize_status(
        "r1", store.path, events.append, formats=(), out_dir=None, theme="light"
    )

    assert result.status == "awaiting_review"
    assert [e["type"] for e in events] == ["run_awaiting_review"]


def _waiting_run(make_run, **changes):
    """A saved run with two answers that wait for the human."""
    made = make_run(task_id="run_plain_20260101_000000", models=("a",))
    project = dataclasses.replace(made.project, human=HumanReview(100), **changes)
    path = made.path.replace("plain", "review")
    run = Store.create(
        path, project, run_id="run_review_20260101_000000", mode="local", durable=False
    )
    for question in project.questions:
        run.add_reference(question.id, "ref", "generated", None)
        _answer(run, project.candidates[0].id, question.id)
    run.set_status("awaiting_review")
    run.close()
    return "/api/results/run_review_20260101_000000/review"


@pytest.mark.parametrize(
    "summary_judge, status", [("judge", "awaiting_review"), (None, "completed")]
)
def test_the_api_serves_the_queue_until_it_is_empty(
    client, make_run, summary_judge, status
):
    url = _waiting_run(make_run, summary_judge=summary_judge)

    item = client.get(url).json["item"]
    assert "candidate_id" not in item
    reply = client.post(f"{url}/{item['position']}", json={"score": 90}).json

    assert reply["progress"]["graded"] == 1
    assert reply["item"] is None
    assert reply["status"] == status


def test_the_api_skips_what_is_left(client, make_run):
    url = _waiting_run(make_run)

    reply = client.post(f"{url}/skip").json

    assert (reply["progress"]["skipped"], reply["item"]) == (1, None)


@pytest.mark.parametrize(
    "body", [{}, {"score": 50, "skip": True}, {"score": 101}, {"score": "9"}]
)
def test_the_api_refuses_a_bad_grade(client, make_run, body):
    url = _waiting_run(make_run)

    assert client.post(f"{url}/1", json=body).status_code == 400


def test_only_a_waiting_run_can_be_reviewed(client, make_run):
    make_run(status="completed")

    reply = client.get("/api/results/run_x_20260101_000000/review")

    assert reply.status_code == 409


@pytest.mark.parametrize("success, state", [(True, "graded"), (False, "judge_error")])
def test_the_cli_reports_each_grade_with_its_judge(success, state):
    events = []

    _legacy_to_v1(
        "r1",
        {"type": "grading_done", "judge": "j1", "success": success},
        events.append,
    )

    assert [(e["type"], e["state"], e["judge"]) for e in events] == [
        ("cell", state, "j1")
    ]
