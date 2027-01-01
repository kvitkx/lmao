"""The states of a saved run and the events rebuilt from it.

The results of a run are rows of its store (`core.store`). A resumed run gets
a fresh event stream: `replay_events` puts the UI in the state the run was
left in.
"""

from .run import (
    PHASE_ANSWER,
    PHASE_GRADING,
    PHASE_REFERENCE,
    PHASE_SUMMARY,
)
from .scoring import STATUS_GENERATION_ERROR, STATUS_JUDGE_ERROR

# Everything the server stores lives under one directory: one Docker volume.
DATA_DIR = "data"

# State of a whole run.
RUN_RUNNING = "running"
# The automated work is done; answers of the human sample wait for a score.
RUN_AWAITING_REVIEW = "awaiting_review"
RUN_COMPLETED = "completed"
RUN_STOPPED = "stopped"
RUN_ERROR = "error"
# A run that still says "running" belongs to a server that died.
RESUMABLE_RUNS = (RUN_STOPPED, RUN_ERROR, RUN_RUNNING, RUN_AWAITING_REVIEW)

SOURCE_GENERATED = "generated"
SOURCE_PROVIDED = "provided"
SOURCE_NONE = "none"
# Generation is off and the project gives no reference.
SOURCE_OFF = "off"


def replay_events(store) -> list[dict]:
    """Rebuilds the events of the steps a saved run has finished.

    A resumed run gets a fresh event stream. These events put the UI in the
    state the run was left in. A skipped grading (a failed answer) counts as
    finished but has no event, as in a live run.

    Args:
        store (Store): The run store.

    Returns:
        list[dict]: The `*_done` events, with the progress at each of them.
    """
    project = store.project
    models = {j.id: j.model for j in project.judges}
    reference_model = models.get(project.reference_judge, "")
    summary_model = models.get(project.summary_judge, "")
    total = store.status()["total_steps"]
    questions = project.questions
    candidates = project.candidates
    refs = store.reference_statuses()
    answers, grades = store.answer_and_grade_statuses()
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
        ref = refs.get(question.id)
        if ref is not None:
            source, has_text = ref
            done += 1
            add(
                "reference_done",
                PHASE_REFERENCE,
                reference_model,
                question.id,
                success=has_text,
                source=source,
            )

    for candidate in candidates:
        for question in questions:
            ans = answers.get((candidate.id, question.id))
            if ans is not None:
                status, error = ans
                done += 1
                add(
                    "answer_done",
                    PHASE_ANSWER,
                    candidate.label,
                    question.id,
                    success=status != STATUS_GENERATION_ERROR,
                    error=error,
                )

    for candidate in candidates:
        for question in questions:
            ans = answers.get((candidate.id, question.id))
            if ans is None:
                continue
            status, _ = ans
            if status == STATUS_GENERATION_ERROR:
                done += len(project.judges)
                continue
            for g_status, g_error in grades.get((candidate.id, question.id), ()):
                done += 1
                failed = g_status == STATUS_JUDGE_ERROR
                add(
                    "grading_done",
                    PHASE_GRADING,
                    candidate.label,
                    question.id,
                    success=not failed,
                    error=g_error if failed else None,
                )

    if store.has_analysis():
        done += 1
        add("summary_done", PHASE_SUMMARY, summary_model, None, success=True)

    return events
