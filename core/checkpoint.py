"""The saved run: its format, its files and the events rebuilt from it.

Every step is saved as it finishes (`Checkpoint`), so a run can be stopped
between two steps and resumed later, also after an error or after the server
died. The results file always holds a valid summary, so every state of a run
can be shown.
"""

import os

from .jsonfile import write_json
from .run import (
    PHASE_ANSWER,
    PHASE_GRADING,
    PHASE_REFERENCE,
    PHASE_SUMMARY,
    Run,
    step_key,
)
from .scoring import (
    STATUS_GENERATION_ERROR,
    STATUS_JUDGE_ERROR,
    recommend,
    summarize_model,
)

SCHEMA_VERSION = 4
# Everything the server stores lives under one directory: one Docker volume.
DATA_DIR = "data"
HISTORY_DIR = os.path.join(DATA_DIR, "history")

# State of a whole run in evaluation_results.json.
RUN_RUNNING = "running"
RUN_COMPLETED = "completed"
RUN_STOPPED = "stopped"
RUN_ERROR = "error"
# A file that still says "running" belongs to a run whose server died.
RESUMABLE_RUNS = (RUN_STOPPED, RUN_ERROR, RUN_RUNNING)

SOURCE_GENERATED = "generated"
SOURCE_PROVIDED = "provided"
SOURCE_NONE = "none"


def new_question(index: int, test_case: dict) -> dict:
    provided = (test_case.get("reference") or "").strip()
    return {
        "id": f"q{index}",
        "tag": test_case.get("tag", f"Q{index}"),
        "question": test_case.get("question", ""),
        "specific_rationale": test_case.get("specific_rationale", ""),
        "reference": {
            "text": provided or None,
            "source": SOURCE_PROVIDED if provided else SOURCE_NONE,
        },
        "no_reference": not provided,
        "results": [],
    }


def entry_for(question: dict, model: str) -> dict | None:
    return next((e for e in question["results"] if e["model_name"] == model), None)


def aggregate(questions: list, candidates: list, footprints: dict) -> list[dict]:
    """Per-model aggregates of the answers saved so far."""
    entries = {model: [] for model in candidates}
    for question in questions:
        for entry in question["results"]:
            entries[entry["model_name"]].append(
                {
                    "status": entry["status"],
                    "score": entry["score"],
                    "no_reference": question["no_reference"],
                    "tps": entry["tps"],
                    "cps": entry["cps"],
                    "time_sec": entry["time_sec"],
                    "tokens": entry["tokens"],
                    "chars": entry["chars"],
                }
            )
    return [
        summarize_model(model, entries[model], footprints[model])
        for model in candidates
    ]


def replay_events(saved: dict) -> list[dict]:
    """Rebuilds the events of the steps a saved run has finished.

    A resumed run gets a fresh event stream. These events put the UI in the
    state the run was left in. A skipped grading (a failed answer) counts as
    finished but has no event, as in a live run.

    Args:
        saved (dict): The content of evaluation_results.json.

    Returns:
        list[dict]: The `*_done` events, with the progress at each of them.
    """
    judge = saved["judge_model"]
    total = saved["progress"]["total"]
    finished = set(saved["finished_steps"])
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


class Checkpoint:
    """Writes the files of a run after every step.

    The results file always holds a valid summary (aggregates of what is graded
    so far, without the judge's text), so every state of a run can be shown.
    """

    def __init__(
        self,
        folder: str,
        header: dict,
        questions: list,
        candidates: list,
        metrics: dict,
        footprints: dict,
    ):
        self.folder = folder
        self.header = header
        self.questions = questions
        self.candidates = candidates
        self.metrics = metrics
        self.footprints = footprints
        self.run: Run | None = None

    def save(self, status: str, summary: dict | None = None, finished_at=None) -> None:
        models = aggregate(self.questions, self.candidates, self.footprints)
        if summary is None:
            summary = {
                "models": models,
                "recommendation": recommend(models),
                "text": "",
            }

        write_json(
            os.path.join(self.folder, "technical_metrics.json"),
            {
                "task_id": self.header["task_id"],
                "judge_model": self.header["judge_model"],
                "mode": self.header["mode"],
                "metrics": self.metrics,
                "footprints": self.footprints,
            },
        )
        write_json(
            os.path.join(self.folder, "evaluation_results.json"),
            {
                "schema_version": SCHEMA_VERSION,
                **self.header,
                "status": status,
                "progress": {"done": self.run.done, "total": self.run.total},
                "finished_steps": sorted(self.run.finished),
                "finished_at": finished_at,
                "questions_results": self.questions,
                "summary": summary,
            },
        )
