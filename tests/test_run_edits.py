"""
Unit tests for the edits of a saved run: resets, candidates and the judge.
"""

from unittest.mock import MagicMock, patch

import pytest
from payloads import judged

from core.edits import with_candidates, with_judges, without_candidate
from core.form import build_project
from core.ollama_client import OllamaClient
from core.project import Judge, ProjectError, Provider
from core.snapshot import build_snapshot
from core.store import Store, StoreError

RUN = "run_x_20260101_000000"
LOCAL = Provider("local", "ollama", "http://localhost:11434")
REMOTE = Provider("remote", "openai_compat", "https://api.example.com/v1")
PROVIDERS = {"local": LOCAL, "remote": REMOTE}


def _project(models=("a", "b"), provided=False, judge_provider="local"):
    cases = [{"question": "Q1"}, {"question": "Q2"}]
    if provided:
        cases[0]["reference"] = "Four."
    return build_project(
        judged(
            {
                "judge_provider": judge_provider,
                "judge": "j",
                "candidate_provider": "local",
                "candidates": list(models),
                "test_cases": cases,
            }
        ),
        PROVIDERS,
    )


@pytest.fixture
def made(tmp_path):
    opened = []

    def make(provided=False, models=("a", "b")):
        store = Store.create(
            str(tmp_path / f"{len(opened)}.sqlite"),
            _project(models, provided),
            run_id=RUN,
            mode="local",
            durable=False,
        )
        opened.append(store)
        return store

    yield make
    for store in opened:
        store.close()


def _answer(store, question, candidate):
    return store.add_answer(
        question,
        candidate,
        status="ok",
        text="4",
        done_reason="stop",
        error=None,
        truncated=False,
        call_id=None,
        input_sha256="x",
    )


def _grade(store, answer_id, score=95):
    store.add_grade(
        answer_id,
        "judge",
        status="ok",
        category="perfect",
        score=score,
        comment="fine",
        error=None,
        call_id=None,
    )


def _finish(store, errors=(), no_reference=()):
    """Every step done. Returns the answer ids by (candidate id, question id)."""
    for question in store.project.questions:
        if question.id in no_reference:
            store.add_reference(question.id, None, "none")
        else:
            source = "provided" if question.reference else "generated"
            store.add_reference(question.id, "R", source)
    ids = {}
    for candidate in store.project.candidates:
        for question in store.project.questions:
            slot = (candidate.id, question.id)
            ids[slot] = _answer(store, question.id, candidate.id)
    for slot, answer_id in ids.items():
        if slot in errors:
            store.add_grade(
                answer_id,
                "judge",
                status="judge_error",
                category=None,
                score=None,
                comment="",
                error="bad json",
                call_id=None,
            )
        else:
            _grade(store, answer_id)
    store.add_analysis(
        {
            "models": [],
            "recommendation": {
                "model": None,
                "rule": "none_graded",
                "confidence": "low",
            },
            "text": "done",
        }
    )
    store.set_status("completed")
    return ids


# --- resets -----------------------------------------------------------------


def test_a_finished_run_has_every_step_done(made):
    store = made()
    _finish(store)

    assert store.done_count() == len(store.finished_steps()) == 11
    assert store.status()["total_steps"] == 11


def test_resetting_an_answer_drops_its_grade_and_the_summary(made):
    store = made()
    _finish(store)

    store.reset("answer", "q1", "c1")

    assert [q.id for q in store.pending_answers("c1")] == ["q1"]
    assert list(store.pending_answers("c2")) == []
    steps = store.finished_steps()
    assert {"answer:a:q1", "grading:a:q1", "summary:j:"}.isdisjoint(steps)
    assert len(steps) == 8
    assert store.status()["status"] == "stopped"
    fresh = _answer(store, "q1", "c1")
    assert [g["answer_id"] for g in store.pending_grades()] == [fresh]


def test_resetting_a_grade_keeps_the_answer(made):
    store = made()
    ids = _finish(store)

    store.reset("grade", "q2", "c2")

    assert [g["answer_id"] for g in store.pending_grades()] == [ids[("c2", "q2")]]
    assert list(store.pending_answers("c2")) == []
    assert "grading:b:q2" not in store.finished_steps()
    assert "answer:b:q2" in store.finished_steps()


def test_resetting_a_reference_drops_the_grades_made_against_it(made):
    store = made()
    ids = _finish(store)

    store.reset("reference", "q1")

    assert [q.id for q in store.pending_references()] == ["q1"]
    pending = sorted(g["answer_id"] for g in store.pending_grades())
    assert pending == sorted([ids[("c1", "q1")], ids[("c2", "q1")]])


def test_a_reset_of_something_that_does_not_exist_is_refused(made):
    store = made()
    _finish(store)

    with pytest.raises(StoreError, match="unknown question"):
        store.reset("answer", "q9", "c1")
    with pytest.raises(StoreError, match="unknown candidate"):
        store.reset("grade", "q1", "c9")
    with pytest.raises(StoreError, match="unknown candidate"):
        store.reset("answer", "q1")
    with pytest.raises(ValueError):
        store.reset("reference", "q1", "c1")
    with pytest.raises(ValueError):
        store.reset("summary", "q1")


def test_the_summary_is_current_only_while_nothing_is_newer(made):
    store = made()
    ids = _finish(store)
    assert store.has_analysis()

    _grade(store, ids[("c1", "q1")], score=91)

    assert not store.has_analysis()
    assert build_snapshot(store)["summary"]["text"] == ""
    store.add_analysis(
        {"models": [], "recommendation": {}, "text": "again"},
    )
    assert build_snapshot(store)["summary"]["text"] == "again"


# --- candidates -------------------------------------------------------------


def test_an_added_candidate_is_the_only_one_with_work_to_do(made):
    store = made()
    _finish(store)

    store.change_candidates(
        with_candidates(store.project, ["c"], store.used_candidate_ids()),
        reason="added c",
    )

    assert [c.id for c in store.project.candidates] == ["c1", "c2", "c3"]
    assert [q.id for q in store.pending_answers("c3")] == ["q1", "q2"]
    assert list(store.pending_answers("c1")) == []
    assert store.status()["total_steps"] == 15
    assert store.status()["status"] == "stopped"
    assert not store.has_analysis()
    reader = Store.open(store.path, readonly=True)
    try:
        assert reader.project == store.project
    finally:
        reader.close()


def test_a_removed_candidate_keeps_its_rows_and_loses_its_results(made):
    store = made()
    _finish(store)

    store.change_candidates(without_candidate(store.project, "c1"), reason="removed")

    data = build_snapshot(store)
    assert data["candidates"] == ["b"]
    assert [m["model"] for m in data["summary"]["models"]] == ["b"]
    assert all(len(q["results"]) == 1 for q in data["questions_results"])
    assert list(store.pending_grades()) == []
    assert store.done_count() == 6
    assert store._conn.execute("SELECT COUNT(*) FROM answers").fetchone()[0] == 4
    assert store.used_candidate_ids() == {"c1", "c2"}
    again = with_candidates(store.project, ["a"], store.used_candidate_ids())
    assert [c.id for c in again.candidates] == ["c2", "c3"]


def test_the_candidates_of_a_project_are_edited_without_surprises():
    project = _project()

    added = with_candidates(project, [" c ", "c", "a", ""], {"c3"})
    assert [(c.id, c.model, c.provider) for c in added.candidates][2:] == [
        ("c4", "c", "local")
    ]
    with pytest.raises(ProjectError, match="already candidates"):
        with_candidates(project, ["a", "b"], set())
    with pytest.raises(ProjectError, match="unknown candidate"):
        without_candidate(project, "c9")
    one = without_candidate(project, "c1")
    with pytest.raises(ProjectError, match="at least one"):
        without_candidate(one, "c2")


# --- the judge --------------------------------------------------------------


def _changed(project, model, provider=LOCAL, judge_id="judge", keep=()):
    """The project with one other judge, after the kept ones. The first judge of
    the result has both roles."""
    judge = Judge(id=judge_id, provider=provider.id, model=model)
    first = (*keep, judge)[0].id
    return with_judges(project, (*keep, judge), first, first, PROVIDERS)


def test_a_judge_that_grades_differently_grades_again(made):
    store = made(provided=True)
    _finish(store)

    store.change_judges(_changed(store.project, "j2"))

    assert [q.id for q in store.pending_references()] == ["q2"]
    assert len(list(store.pending_grades())) == 4
    assert list(store.pending_answers("c1")) == []
    assert store.status()["status"] == "stopped"
    assert build_snapshot(store)["judge_model"] == "j2"


def test_an_added_judge_grades_and_the_kept_one_keeps_its_grades(made):
    store = made()
    _finish(store)

    store.change_judges(
        _changed(store.project, "j2", judge_id="j2", keep=store.project.judges)
    )

    assert {item["judge_id"] for item in store.pending_grades()} == {"j2"}
    entry = build_snapshot(store)["questions_results"][0]["results"][0]
    assert [j["judge"] for j in entry["judgments"]] == ["judge"]


def test_one_grade_of_one_judge_can_be_reset(made):
    store = made()
    _finish(store)
    store.change_judges(
        _changed(store.project, "j2", judge_id="j2", keep=store.project.judges)
    )
    for item in list(store.pending_grades()):
        store.add_grade(
            item["answer_id"],
            "j2",
            status="ok",
            category="acceptable",
            score=70,
            comment="",
            error=None,
            call_id=None,
        )
    entry = build_snapshot(store)["questions_results"][0]["results"][0]
    slot = (
        build_snapshot(store)["questions_results"][0]["id"],
        entry["candidate_id"],
    )

    store.reset("grade", *slot, judge_id="j2", reason="test")

    assert [item["judge_id"] for item in store.pending_grades()] == ["j2"]
    with pytest.raises(StoreError, match="unknown judge"):
        store.reset("grade", *slot, judge_id="x", reason="test")


def test_a_judge_on_another_provider_replaces_the_providers_nobody_uses(made):
    project = made().project

    local = _changed(project, "j")
    remote = _changed(local, "gpt", REMOTE)

    assert [p.id for p in local.providers] == ["local"]
    assert sorted(p.id for p in remote.providers) == ["local", "remote"]
    with pytest.raises(ProjectError, match="unknown provider"):
        with_judges(
            project,
            (Judge(id="judge", provider="nope", model="m"),),
            None,
            None,
            PROVIDERS,
        )


def test_the_judge_of_a_finished_run_is_changed_and_the_run_resumes(
    client, services, installed, spawn, make_run
):
    make_run(RUN, judge="j", models=("m",), status="completed")

    response = client.put(f"/api/results/{RUN}/judges", json=_judges("j2"))

    assert response.status_code == 200
    assert response.get_json() == {"task_id": RUN, "status": "stopped"}
    summary = services.runs.summary(RUN)
    assert (summary["judge_model"], summary["status"]) == ("j2", "stopped")
    assert client.post(f"/api/evaluate/{RUN}/resume").status_code == 202


@pytest.fixture
def installed(local):
    with patch.object(OllamaClient, "get_models", return_value=["j", "j2", "m", "n"]):
        yield


@pytest.fixture
def spawn(services):
    services.spawn = MagicMock()
    return services.spawn


def _judges(model, provider="local", **entry):
    return judged({"judge": model, "judge_provider": provider, **entry})


@pytest.mark.parametrize(
    "body",
    [
        {},
        _judges(" "),
        _judges("j2", "Bad Id"),
        _judges("j2", judge_params={"top_z": 1}),
        {**_judges("j2"), "summary_judge": "x"},
    ],
)
def test_a_bad_judge_request_is_refused(client, installed, make_run, body):
    make_run(RUN, status="completed")

    response = client.put(f"/api/results/{RUN}/judges", json=body)

    assert response.status_code == 400
    assert response.get_json()["error"]


def test_a_run_in_progress_and_a_missing_run_cannot_be_edited(
    client, registry, installed, make_run
):
    make_run(RUN, status="completed")
    registry.add(RUN)
    body = _judges("j2")

    busy = client.put(f"/api/results/{RUN}/judges", json=body)
    missing = client.put("/api/results/run_y_20260101_000000/judges", json=body)

    assert busy.status_code == 409
    assert missing.status_code == 404


def test_a_destination_nobody_confirmed_is_a_409(client, services, make_run):
    services.providers.add("remote", "openai_compat", "https://api.example.com/v1")
    make_run(RUN, status="completed")

    response = client.put(f"/api/results/{RUN}/judges", json=_judges("gpt", "remote"))

    assert response.status_code == 409
    assert response.get_json()["code"] == "confirmation_required"
    assert services.runs.summary(RUN)["judge_model"] == "j"


def test_candidates_are_added_and_removed(client, services, installed, make_run):
    make_run(RUN, models=("m",), questions=1, status="completed")

    added = client.post(f"/api/results/{RUN}/candidates", json={"candidates": ["n"]})
    again = client.post(f"/api/results/{RUN}/candidates", json={"candidates": ["n"]})
    removed = client.delete(f"/api/results/{RUN}/candidates/c1")
    last = client.delete(f"/api/results/{RUN}/candidates/c2")

    assert added.status_code == 200
    assert (again.status_code, removed.status_code, last.status_code) == (400, 200, 400)
    assert services.runs.summary(RUN)["candidates"] == ["n"]
    assert services.runs.summary(RUN)["status"] == "stopped"


def test_a_step_is_reset_through_the_api(client, services, make_run):
    make_run(RUN, models=("m",), questions=1, status="completed")
    path = f"/api/results/{RUN}/resets"

    done = client.post(
        path, json={"kind": "answer", "question_id": "q1", "candidate_id": "c1"}
    )
    reference = client.post(path, json={"kind": "reference", "question_id": "q1"})
    bad_kind = client.post(path, json={"kind": "all", "question_id": "q1"})
    bad_slot = client.post(
        path, json={"kind": "grade", "question_id": "q1", "candidate_id": "c9"}
    )

    assert done.status_code == reference.status_code == 200
    assert done.get_json()["status"] == "stopped"
    assert (bad_kind.status_code, bad_slot.status_code) == (400, 400)
    assert services.runs.summary(RUN)["status"] == "stopped"


def test_the_snapshot_names_the_candidates_by_id_too(made):
    store = made()
    _finish(store)

    assert build_snapshot(store)["candidate_ids"] == ["c1", "c2"]
    store.change_candidates(without_candidate(store.project, "c1"), reason="removed")
    assert build_snapshot(store)["candidate_ids"] == ["c2"]
