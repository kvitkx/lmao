"""
Unit tests for the live state of a run. No model, no disk.
"""

import threading

import pytest

from core.provider import Providers
from core.run import PHASE_ANSWER, Run, RunCancelled, TokenBatch, step_key


def _run(on_event=None, **kwargs):
    events = []

    def callback(task_id, event):
        events.append(event)
        if on_event:
            on_event(event)

    run = Run("t", callback, total=3, providers=Providers(object(), object()), **kwargs)
    return run, events


def test_step_key_has_the_shape_of_the_rows_in_the_ui():
    assert step_key("answer", "m", "q1") == "answer:m:q1"
    assert step_key("reference", None, "q1") == "reference::q1"
    assert step_key("summary", "j") == "summary:j:"


def test_a_resumed_run_starts_with_the_steps_it_has_finished():
    run, _ = _run(finished=["answer:m:q1"])

    assert run.done == 1
    assert run.is_done(PHASE_ANSWER, "m", "q1")
    assert not run.is_done(PHASE_ANSWER, "m", "q2")


def test_check_stops_the_run_once_it_was_asked_to():
    cancel = threading.Event()
    run, _ = _run(cancel=cancel)

    run.check()
    cancel.set()

    with pytest.raises(RunCancelled):
        run.check()


def test_complete_saves_the_run_before_it_reports_the_step():
    order = []
    run, _ = _run(
        on_event=lambda event: order.append(("event", event["progress"]["done"])),
        on_step=lambda: order.append(("saved", None)),
    )

    run.complete("answer_done", PHASE_ANSWER, "m", "q1", success=True)

    assert order == [("saved", None), ("event", 1)]
    assert run.is_done(PHASE_ANSWER, "m", "q1")


def test_advance_counts_a_skipped_step_without_an_event():
    run, events = _run()

    run.advance("grading", "m", "q1")

    assert run.done == 1
    assert events == []


def test_emit_carries_the_phase_the_model_the_question_and_the_progress():
    run, events = _run()

    run.emit("answer_start", PHASE_ANSWER, "m", "q1")

    assert events == [
        {
            "type": "answer_start",
            "phase": "answer",
            "model": "m",
            "question": "q1",
            "progress": {"done": 0, "total": 3},
        }
    ]


def test_token_batch_merges_tokens_until_the_interval_has_passed():
    sent = []
    batch = TokenBatch(sent.append, interval=60)

    batch.push("a")
    batch.push("b")
    assert sent == []
    batch.flush()
    batch.flush()

    assert sent == ["ab"]


def test_token_batch_sends_every_token_with_a_zero_interval():
    sent = []
    batch = TokenBatch(sent.append, interval=0)

    batch.push("a")
    batch.push("b")

    assert sent == ["a", "b"]
