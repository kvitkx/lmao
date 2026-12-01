"""The states of a saved run and the events rebuilt from it.

The results of a run are rows of its store (`core.store`). A resumed run gets
a fresh event stream: `replay_events` puts the UI in the state the run was
left in.
"""

import os

from .run import (
    PHASE_ANSWER,
    PHASE_GRADING,
    PHASE_REFERENCE,
    PHASE_SUMMARY,
    step_key,
)
from .scoring import STATUS_GENERATION_ERROR, STATUS_JUDGE_ERROR

# Everything the server stores lives under one directory: one Docker volume.
DATA_DIR = "data"
HISTORY_DIR = os.path.join(DATA_DIR, "history")

# State of a whole run.
RUN_RUNNING = "running"
RUN_COMPLETED = "completed"
RUN_STOPPED = "stopped"
RUN_ERROR = "error"
# A run that still says "running" belongs to a server that died.
RESUMABLE_RUNS = (RUN_STOPPED, RUN_ERROR, RUN_RUNNING)

SOURCE_GENERATED = "generated"
SOURCE_PROVIDED = "provided"
SOURCE_NONE = "none"


def entry_for(question: dict, model: str) -> dict | None:
    return next((e for e in question["results"] if e["model_name"] == model), None)


def replay_events(saved: dict, finished: set[str]) -> list[dict]:
    """Rebuilds the events of the steps a saved run has finished.

    A resumed run gets a fresh event stream. These events put the UI in the
    state the run was left in. A skipped grading (a failed answer) counts as
    finished but has no event, as in a live run.

    Args:
        saved (dict): The snapshot of the run (`Store.snapshot`).
        finished (set[str]): Its finished steps (`Store.finished_steps`).

    Returns:
        list[dict]: The `*_done` events, with the progress at each of them.
    """
    judge = saved["judge_model"]
    total = saved["progress"]["total"]
    questions = saved["questions_results"]
    candidates = saved["candidates"]
    events = []
    done = 0

    def add(event_type, phase, model, question, **extra):
        events.append(
            {
                "type": event_type,
                "phase": phase,
                "model": model,
                "question": question,
                "progress": {"done": done, "total": total},
                **extra,
            }
        )

    for question in questions:
        if step_key(PHASE_REFERENCE, judge, question["id"]) in finished:
            done += 1
            add(
                "reference_done",
                PHASE_REFERENCE,
                judge,
                question["id"],
                success=not question["no_reference"],
                source=question["reference"]["source"],
            )

    for model in candidates:
        for question in questions:
            if step_key(PHASE_ANSWER, model, question["id"]) in finished:
                done += 1
                entry = entry_for(question, model)
                add(
                    "answer_done",
                    PHASE_ANSWER,
                    model,
                    question["id"],
                    success=entry["status"] != STATUS_GENERATION_ERROR,
                    error=entry["error"],
                )

    for model in candidates:
        for question in questions:
            if step_key(PHASE_GRADING, model, question["id"]) not in finished:
                continue
            done += 1
            entry = entry_for(question, model)
            if entry["status"] == STATUS_GENERATION_ERROR:
                continue
            failed = entry["status"] == STATUS_JUDGE_ERROR
            add(
                "grading_done",
                PHASE_GRADING,
                model,
                question["id"],
                success=not failed,
                error=entry["error"] if failed else None,
            )

    if step_key(PHASE_SUMMARY, judge) in finished:
        done += 1
        add("summary_done", PHASE_SUMMARY, judge, None, success=True)

    return events
