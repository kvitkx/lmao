"""Evaluation Pipeline module.

Orchestrates a blind evaluation run. The judge writes a reference answer per
question (A), every candidate answers every question (B), the judge grades each
answer on its own against the reference without seeing the model name (C), and
Python aggregates the grades into a summary and a recommendation (D).

The phases live in `candidate` (B, served by the candidate provider) and
`judging` (A, C and D, served by the judge provider). `run` holds the live
state of a run and `checkpoint` the saved one. This module sets a run up,
resumes it and decides in which order the phases run.

Local mode runs the phases strictly one after another and keeps one model in
VRAM at a time. Cloud mode (a judge running remotely) runs the judge calls in a
thread pool while the candidates still generate one by one: references are made
and every answer is graded as soon as it is ready.

Every step is saved as it finishes (`Checkpoint`). A run can therefore be
stopped between two steps and resumed later, also after an error or after the
server died: a resumed run skips the steps that are already done.
"""

import os
import threading
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime

from .candidate import CANDIDATE_OPTIONS, answer_all, empty_metrics
from .checkpoint import (
    HISTORY_DIR,
    RUN_COMPLETED,
    RUN_ERROR,
    RUN_RUNNING,
    RUN_STOPPED,
    Checkpoint,
    new_question,
)
from .jsonfile import read_json
from .judge import judge_options
from .judging import grade_entry, make_reference, summarize
from .provider import JUDGE_OLLAMA, JUDGE_OPENAI, Provider, Providers, loaded
from .run import PHASE_ANSWER, PHASE_REFERENCE, Run, RunCancelled, step_key
from .scoring import thresholds
from .version import lmao_version

MODE_LOCAL = "local"
MODE_CLOUD = "cloud"

# Parallel judge calls in cloud mode; lower it if the cloud rate-limits requests.
CLOUD_WORKERS = 4


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class EvaluationPipeline:
    """Manages the lifecycle of an evaluation task.

    The providers are not part of the pipeline: every run brings its own pair.

    Attributes:
        history_dir (str): Directory where evaluation artifacts are stored.
    """

    def __init__(self):
        """Initializes the EvaluationPipeline and creates the history directory."""
        self.history_dir = HISTORY_DIR
        os.makedirs(self.history_dir, exist_ok=True)

    def _run_info(self, providers: Providers) -> dict:
        """How the run is made: written once, kept when the run is resumed."""
        return {
            "started_at": _now(),
            "lmao_version": lmao_version(),
            "ollama_version": providers.candidate.get_version(),
            "candidate_params": {"think": False, **CANDIDATE_OPTIONS},
            "judge_params": judge_options(),
        }

    def run_evaluation(
        self,
        task_id: str,
        payload: dict | None,
        update_status_cb: Callable,
        providers: Providers,
        saved: dict | None = None,
        cancel: threading.Event | None = None,
    ) -> None:
        """Executes the full evaluation process for a given payload.

        Args:
            task_id (str): The unique identifier for the current run.
            payload (dict | None): Configuration data from the UI (candidates,
                judge, judge_provider, base_rationale, test_cases with an
                optional reference each). None when `saved` is given.
            update_status_cb (Callable): Pushes events to the app stream.
            providers (Providers): The provider of the candidates and the
                provider of the judge.
            saved (dict, optional): The content of evaluation_results.json of a
                stopped or failed run. The run continues from it and skips the
                steps it has finished.
            cancel (threading.Event, optional): Set to stop the run between two
                steps. A step in progress is not interrupted.
        """
        run_folder = os.path.join(self.history_dir, task_id)
        os.makedirs(run_folder, exist_ok=True)

        if saved is None:
            judge = payload.get("judge")
            judge_kind = payload.get("judge_provider", JUDGE_OLLAMA)
            candidates = list(dict.fromkeys(payload.get("candidates", [])))
            base_rationale = payload.get("base_rationale", "")
            questions = [
                new_question(index, test_case)
                for index, test_case in enumerate(payload.get("test_cases", []), 1)
            ]
            finished = set()
            technical = {}
            run_info = self._run_info(providers)
        else:
            judge = saved["judge_model"]
            judge_kind = saved["judge_provider"]
            candidates = saved["candidates"]
            base_rationale = saved["base_rationale"]
            questions = saved["questions_results"]
            finished = set(saved["finished_steps"])
            # An answer saved without its step was cut off by a crash: redo it.
            for question in questions:
                question["results"] = [
                    entry
                    for entry in question["results"]
                    if step_key(PHASE_ANSWER, entry["model_name"], question["id"])
                    in finished
                ]
            technical = (
                read_json(os.path.join(run_folder, "technical_metrics.json")) or {}
            )
            run_info = saved.get("run") or self._run_info(providers)

        cloud = judge_kind != JUDGE_OLLAMA
        mode = MODE_CLOUD if cloud else MODE_LOCAL

        known_metrics = technical.get("metrics", {})
        known_footprints = technical.get("footprints", {})
        metrics = {
            model: known_metrics.get(model) or empty_metrics() for model in candidates
        }
        sizes = providers.candidate.get_model_sizes()
        footprints = {}
        for model in candidates:
            footprint = {
                "size_bytes": sizes.get(model) or None,
                "memory_bytes": None,
                "vram_bytes": None,
            }
            footprint.update(
                {
                    k: v
                    for k, v in known_footprints.get(model, {}).items()
                    if v is not None
                }
            )
            footprints[model] = footprint

        checkpoint = Checkpoint(
            run_folder,
            {
                "task_id": task_id,
                "judge_model": judge,
                "judge_provider": judge_kind,
                "mode": mode,
                # An OpenAI judge lives at the API: it cannot be a local candidate.
                "judge_is_candidate": judge_kind != JUDGE_OPENAI
                and judge in candidates,
                "candidates": candidates,
                "base_rationale": base_rationale,
                "run": run_info,
                "thresholds": thresholds(),
            },
            questions,
            candidates,
            metrics,
            footprints,
        )
        total = len(questions) * (1 + 2 * len(candidates)) + 1
        run = Run(
            task_id,
            update_status_cb,
            total=total,
            providers=providers,
            cancel=cancel,
            finished=finished,
            on_step=lambda: checkpoint.save(RUN_RUNNING),
        )
        checkpoint.run = run
        checkpoint.save(RUN_RUNNING)

        runner = self._run_cloud if cloud else self._run_local
        try:
            summary = runner(
                run, judge, candidates, questions, metrics, footprints, base_rationale
            )
        except RunCancelled:
            checkpoint.save(RUN_STOPPED, finished_at=_now())
            update_status_cb(
                task_id,
                {
                    "type": "cancelled",
                    "message": "Run stopped.",
                    "progress": {"done": run.done, "total": total},
                },
            )
            return
        except Exception:
            checkpoint.save(RUN_ERROR, finished_at=_now())
            raise

        checkpoint.save(RUN_COMPLETED, summary=summary, finished_at=_now())
        update_status_cb(
            task_id,
            {"type": "completed", "message": "All tasks completed successfully."},
        )

    # --- orchestration ------------------------------------------------------

    def _run_local(
        self, run, judge, candidates, questions, metrics, footprints, base_rationale
    ) -> dict:
        """A, B, C and D strictly one after another, one model in VRAM at a time."""
        judge_provider: Provider = run.providers.judge
        pending = [
            question
            for question in questions
            if not run.is_done(PHASE_REFERENCE, judge, question["id"])
        ]
        if pending:
            with loaded(judge_provider, judge):
                for question in pending:
                    make_reference(run, judge, question)

        for model in candidates:
            answer_all(run, model, questions, metrics[model], footprints[model])

        # Grading and the summary share one load of the judge. Grading goes
        # model by model, the same order as in cloud mode.
        with loaded(judge_provider, judge):
            for model in candidates:
                for question, entry in self._entries_of(model, questions):
                    grade_entry(run, judge, question, base_rationale, entry)
            return summarize(run, judge, questions, candidates, footprints)

    def _run_cloud(
        self, run, judge, candidates, questions, metrics, footprints, base_rationale
    ) -> dict:
        """Judge calls run in a pool while the candidates generate one by one."""
        pool = ThreadPoolExecutor(max_workers=CLOUD_WORKERS)
        try:
            references = {
                question["id"]: pool.submit(make_reference, run, judge, question)
                for question in questions
            }
            gradings = []

            def grade_when_answered(question, entry):
                gradings.append(
                    pool.submit(
                        self._grade_after,
                        references[question["id"]],
                        run,
                        judge,
                        question,
                        base_rationale,
                        entry,
                    )
                )

            # Answers saved before a stop: grade what is still ungraded.
            for question in questions:
                for entry in question["results"]:
                    grade_when_answered(question, entry)

            for model in candidates:
                answer_all(
                    run,
                    model,
                    questions,
                    metrics[model],
                    footprints[model],
                    grade_when_answered,
                )

            # Surface any exception raised in a worker thread.
            for future in [*references.values(), *gradings]:
                future.result()
        except BaseException:
            pool.shutdown(wait=True, cancel_futures=True)
            raise
        pool.shutdown(wait=True)

        return summarize(run, judge, questions, candidates, footprints)

    @staticmethod
    def _grade_after(reference: Future, *args) -> None:
        """Waits for the question's reference, then grades (cloud mode)."""
        reference.result()
        grade_entry(*args)

    @staticmethod
    def _entries_of(model: str, questions: list):
        """Yields (question, entry) for the answers of one model, in question order."""
        for question in questions:
            for entry in question["results"]:
                if entry["model_name"] == model:
                    yield question, entry
