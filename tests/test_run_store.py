"""
Unit tests for the saved runs on disk. No Flask, no HTTP.
"""

import os

import pytest

from api.errors import ApiError
from api.run_store import RunStore

RUN = "run_x_20260101_000000"


@pytest.fixture
def runs(tmp_path):
    return RunStore(str(tmp_path / "history"))


def test_there_are_no_ids_without_a_history_directory(runs):
    assert runs.ids() == []


@pytest.mark.parametrize(
    "task_id", ["nope", ".hidden", "run_", "run_a/../../x", "run_a\n", None, 5]
)
def test_an_id_that_is_not_a_run_id_is_a_400(runs, task_id):
    assert runs.path(task_id) is None
    with pytest.raises(ApiError) as error:
        runs.folder(task_id)

    assert (error.value.message, error.value.status) == ("Invalid task_id", 400)


def test_read_returns_a_saved_run_and_none_for_anything_else(runs, make_run):
    make_run(RUN, history=runs.history_dir, judge="j")
    old = os.path.join(runs.history_dir, "run_old_20260101_000000")
    os.makedirs(old)
    with open(os.path.join(old, "evaluation_results.json"), "w", encoding="utf-8") as f:
        f.write("{}")

    assert runs.read(RUN)["judge_model"] == "j"
    assert runs.read("run_old_20260101_000000") is None
    assert runs.read("run_missing_20260101_000000") is None
    assert runs.read("nope") is None


def test_summary_names_the_run_without_reading_an_answer(runs, make_run):
    store = make_run(
        RUN, history=runs.history_dir, judge="j", models=("a", "b"), questions=3
    )
    store.add_reference("q1", "R", "provided")

    assert runs.summary(RUN) == {
        "status": "running",
        "progress": {"done": 1, "total": 16},
        "judge_model": "j",
        "judge_provider": "ollama",
        "candidates": ["a", "b"],
        "models": 2,
        "questions": 3,
    }
    assert runs.summary("nope") is None


def test_load_returns_the_snapshot_and_names_what_is_wrong(runs, make_run):
    make_run(RUN, history=runs.history_dir, models=("m",))

    data = runs.load(RUN)

    assert data["candidates"] == ["m"]
    assert data["metrics"]["m"]["tokens_generated"] == 0
    assert "finished_steps" not in data
    with pytest.raises(ApiError) as missing:
        runs.load("run_missing_20260101_000000")
    assert missing.value.status == 404
    with pytest.raises(ApiError) as invalid:
        runs.load("nope")
    assert invalid.value.status == 400


def test_a_title_is_stored_and_an_empty_one_restores_the_default(runs, make_run):
    make_run(RUN, history=runs.history_dir)

    runs.set_title(RUN, "mine")
    assert runs.title(RUN) == "mine"
    runs.set_title(RUN, "")

    assert runs.title(RUN) is None
    assert not os.path.exists(os.path.join(runs.path(RUN), "meta.json"))
    assert runs.title("nope") is None


def test_delete_removes_the_folder_and_a_missing_run_is_a_404(runs, make_run):
    make_run(RUN, history=runs.history_dir)

    runs.delete(RUN)

    assert not os.path.exists(os.path.join(runs.history_dir, RUN))
    with pytest.raises(ApiError) as error:
        runs.delete(RUN)
    assert error.value.status == 404
