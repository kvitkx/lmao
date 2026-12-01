"""Evaluation Pipeline module.

Orchestrates a blind evaluation run. The judge writes a reference answer per
question (A), every candidate answers every question (B), the judge grades each
answer on its own against the reference without seeing the model name (C), and
Python aggregates the grades into a summary and a recommendation (D).

A run is defined by a `Project` and lives in a `Store`. Every result is saved
as it is made, and a step is finished when its result is in the store, so a run
can be stopped between two steps and resumed later, also after an error or
after the server died: a resumed run skips exactly the steps that are done.

The phases live in `candidate` (B, served by the candidate provider) and
`judging` (A, C and D, served by the judge provider). `run` holds the live
state of a run. This module sets a run up, resumes it and decides in which
order the phases run.

Local mode runs the phases strictly one after another and keeps one model in
VRAM at a time. Cloud mode (a judge running remotely) runs the judge calls in a
thread pool while the candidates still generate one by one: references are made
and every answer is graded as soon as it is ready.
"""

import os
import threading
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor

from .candidate import answer_all
from .checkpoint import HISTORY_DIR, RUN_COMPLETED, RUN_ERROR, RUN_RUNNING, RUN_STOPPED
from .judging import grade_entry, make_reference, summarize
from .project import Project
from .provider import Providers, loaded
from .run import PHASE_REFERENCE, Run, RunCancelled
from .store import Store
from .version import lmao_version

MODE_LOCAL = "local"
MODE_CLOUD = "cloud"

# Parallel judge calls in cloud mode; lower it if the cloud rate-limits requests.
CLOUD_WORKERS = 4


def _mode_of(project: Project) -> str:
    kind = project.provider(project.judge.provider).kind
    return MODE_LOCAL if kind == "ollama" else MODE_CLOUD


class EvaluationPipeline:
    """Manages the lifecycle of an evaluation task.

    The providers are not part of the pipeline: every run brings its own pair.

    Attributes:
        history_dir (str): Directory where the run folders are stored.
        durable (bool): Whether every step is flushed to disk (see `Store`).
    """

    def __init__(self, durable: bool = True):
        """Initializes the EvaluationPipeline and creates the history directory."""
        self.history_dir = HISTORY_DIR
        self.durable = durable
        os.makedirs(self.history_dir, exist_ok=True)

    def run_evaluation(
        self,
        task_id: str,
        project: Project,
        update_status_cb: Callable,
        providers: Providers,
        cancel: threading.Event | None = None,
        text: str | None = None,
    ) -> None:
        """Starts a run: writes its folder and executes it.

        Args:
            task_id (str): The id of the run, also the name of its folder.
            project (Project): The definition of the run.
            update_status_cb (Callable): Pushes events to the app stream.
            providers (Providers): The provider of the candidates and the
                provider of the judge.
            cancel (threading.Event, optional): Set to stop the run between two
                steps. A step in progress is not interrupted.
            text (str, optional): The project file as it was given, kept byte
                for byte. Defaults to the canonical text of `project`.

        Raises:
            StoreError: If the folder already holds a run.
        """
        store = Store.create(
            os.path.join(self.history_dir, task_id),
            project,
            run_id=task_id,
            mode=_mode_of(project),
            text=text,
            lmao_version=lmao_version(),
            durable=self.durable,
        )
        self._run(store, update_status_cb, providers, cancel)

    def resume_evaluation(
        self,
        task_id: str,
        update_status_cb: Callable,
        providers: Providers,
        cancel: threading.Event | None = None,
    ) -> None:
        """Continues a stopped or failed run from its saved results.

        Raises:
            StoreError: If the folder does not hold a run of this format.
        """
        store = Store.open(
            os.path.join(self.history_dir, task_id), durable=self.durable
        )
        store.set_status(RUN_RUNNING)
        self._run(store, update_status_cb, providers, cancel)

    # --- orchestration ------------------------------------------------------

    def _run(
        self,
        store: Store,
        update_status_cb: Callable,
        providers: Providers,
        cancel: threading.Event | None,
    ) -> None:
        try:
            state = store.status()
            task_id = state["run_id"]
            run = Run(
                task_id,
                update_status_cb,
                total=state["total_steps"],
                providers=providers,
                cancel=cancel,
                finished=store.finished_steps(),
                store=store,
                project=store.project,
                versions=self._prepare(store, providers),
            )
            questions = store.snapshot()["questions_results"]

            runner = self._run_cloud if state["mode"] == MODE_CLOUD else self._run_local
            try:
                runner(run, questions)
            except RunCancelled:
                store.set_status(RUN_STOPPED)
                update_status_cb(
                    task_id,
                    {
                        "type": "cancelled",
                        "message": "Run stopped.",
                        "progress": {"done": run.done, "total": run.total},
                    },
                )
                return
            except Exception as e:
                # The text of an exception of a model SDK can name the request
                # and its URL; only its class reaches the results. The traceback
                # keeps the detail in the server log.
                store.set_status(RUN_ERROR, error=f"{type(e).__name__}.")
                raise

            store.set_status(RUN_COMPLETED)
            update_status_cb(
                task_id,
                {"type": "completed", "message": "All tasks completed successfully."},
            )
        finally:
            store.close()

    @staticmethod
    def _prepare(store: Store, providers: Providers) -> dict:
        """Records the engines and the sizes of the models once per execution.

        Returns:
            dict: The server version by provider id.
        """
        project = store.project
        served = {project.judge.provider: providers.judge}
        served.update({c.provider: providers.candidate for c in project.candidates})

        versions = {}
        for provider_id, provider in served.items():
            version = provider.get_version()
            store.set_runtime(
                provider_id, getattr(provider, "runtime_name", None), version
            )
            versions[provider_id] = version

        sizes = providers.candidate.get_model_sizes()
        for candidate in project.candidates:
            store.upsert_model(
                candidate.provider,
                candidate.model,
                size_bytes=sizes.get(candidate.model) or None,
            )
        return versions

    def _run_local(self, run: Run, questions: list) -> dict:
        """A, B, C and D strictly one after another, one model in VRAM at a time."""
        project = run.project
        judge = project.judge.model
        pending = [
            question
            for question in questions
            if not run.is_done(PHASE_REFERENCE, judge, question["id"])
        ]
        if pending:
            with loaded(run.providers.judge, judge):
                for question in pending:
                    make_reference(run, question)

        for candidate in project.candidates:
            answer_all(run, candidate, questions)

        # Grading and the summary share one load of the judge. Grading goes
        # model by model, the same order as in cloud mode.
        with loaded(run.providers.judge, judge):
            for candidate in project.candidates:
                for question, entry in self._entries_of(candidate.label, questions):
                    grade_entry(run, question, entry)
            return summarize(run, questions)

    def _run_cloud(self, run: Run, questions: list) -> dict:
        """Judge calls run in a pool while the candidates generate one by one."""
        pool = ThreadPoolExecutor(max_workers=CLOUD_WORKERS)
        try:
            references = {
                question["id"]: pool.submit(make_reference, run, question)
                for question in questions
            }
            gradings = []

            def grade_when_answered(question, entry):
                gradings.append(
                    pool.submit(
                        self._grade_after,
                        references[question["id"]],
                        run,
                        question,
                        entry,
                    )
                )

            # Answers saved before a stop: grade what is still ungraded.
            for question in questions:
                for entry in question["results"]:
                    grade_when_answered(question, entry)

            for candidate in run.project.candidates:
                answer_all(run, candidate, questions, grade_when_answered)

            # Surface any exception raised in a worker thread.
            for future in [*references.values(), *gradings]:
                future.result()
        except BaseException:
            pool.shutdown(wait=True, cancel_futures=True)
            raise
        pool.shutdown(wait=True)

        return summarize(run, questions)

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
