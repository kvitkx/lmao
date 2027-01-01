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
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor

from .candidate import answer_candidate
from .checkpoint import DATA_DIR, RUN_COMPLETED, RUN_ERROR, RUN_RUNNING, RUN_STOPPED
from .judging import (
    grade_answer,
    grade_answers,
    make_reference,
    make_references,
    summarize,
)
from .kinds import EXCLUSIVE, placement
from .locality import locate
from .project import Judge, Project
from .provider import ProviderResolver, UnloadFailed, loaded
from .registry import ProviderRecord
from .run import PHASE_GRADING, Run, RunCancelled
from .scoring import STATUS_GENERATION_ERROR
from .store import Store, run_path
from .version import lmao_version

MODE_LOCAL = "local"
MODE_CLOUD = "cloud"


def run_mode(
    judges: Sequence[tuple[ProviderRecord, str]],
    candidates: Iterable[ProviderRecord],
) -> str:
    """`local` when the judges have to take turns, else `cloud`.

    A judge on hardware of its own (an API, a cloud model, another machine)
    grades while the candidates still answer. One that shares their hardware
    waits its turn, one model in memory at a time. Several judges also take turns
    as soon as one of them needs hardware of its own. A snapshot for the report,
    and what picks the runner of the run.

    Args:
        judges (Sequence): The provider record and the model of every judge.
    """
    placed = [
        placement(j.kind, locate(j.base_url, j.url_source), model, j.lane)
        for j, model in judges
    ]
    exclusive = {p.group for p in placed if p.lane == EXCLUSIVE}
    shared = any(
        placement(r.kind, locate(r.base_url, r.url_source), lane=r.lane).group
        in exclusive
        for r in candidates
    )
    if not placed or shared or (len(placed) > 1 and exclusive):
        return MODE_LOCAL
    return MODE_CLOUD


class EvaluationPipeline:
    """Manages the lifecycle of an evaluation task.

    The providers are not part of the pipeline: every run brings its own pair.

    Attributes:
        history_dir (str): Directory where the run files are stored.
        durable (bool): Whether every step is flushed to disk (see `Store`).
    """

    def __init__(self, durable: bool = True, *, data_dir: str = DATA_DIR):
        """Initializes the EvaluationPipeline and creates the history directory."""
        self.data_dir = data_dir
        self.history_dir = os.path.join(data_dir, "history")
        self.durable = durable
        os.makedirs(self.history_dir, exist_ok=True)

    def run_evaluation(
        self,
        task_id: str,
        project: Project,
        update_status_cb: Callable,
        resolver: ProviderResolver,
        cancel: threading.Event | None = None,
        text: str | None = None,
        *,
        mode: str,
        exposures: Mapping[str, str] | None = None,
        notes: Sequence[str] = (),
    ) -> None:
        """Starts a run: writes its folder and executes it.

        Args:
            task_id (str): The id of the run, also the name of its file.
            project (Project): The definition of the run.
            update_status_cb (Callable): Pushes events to the app stream.
            resolver (ProviderResolver): Maps provider ids to `Provider` instances.
            cancel (threading.Event, optional): Set to stop the run between two
                steps. A step in progress is not interrupted.
            text (str, optional): The project file as it was given, kept byte
                for byte. Defaults to the canonical text of `project`.
            mode (str): "local" or "cloud", a snapshot for the report: the
                caller knows the lane of the judge.
            exposures (Mapping, optional): Where each provider is reachable
                (`loopback`, `host` or `network`), by provider id.
            notes (Sequence, optional): What the caller found out about the
                setup of the providers; saved as warnings of the run.

        Raises:
            StoreError: If the file already holds a run.
        """
        store = Store.create(
            run_path(self.history_dir, task_id),
            project,
            run_id=task_id,
            mode=mode,
            exposures=exposures,
            text=text,
            lmao_version=lmao_version(),
            durable=self.durable,
        )
        self._run(store, update_status_cb, resolver, cancel, notes)

    def resume_evaluation(
        self,
        task_id: str,
        update_status_cb: Callable,
        resolver: ProviderResolver,
        cancel: threading.Event | None = None,
        notes: Sequence[str] = (),
    ) -> None:
        """Continues a stopped or failed run from its saved results.

        Raises:
            StoreError: If the file does not hold a run of this format.
        """
        store = Store.open(run_path(self.history_dir, task_id), durable=self.durable)
        store.set_status(RUN_RUNNING)
        self._run(store, update_status_cb, resolver, cancel, notes)

    # --- orchestration ------------------------------------------------------

    def _run(
        self,
        store: Store,
        update_status_cb: Callable,
        resolver: ProviderResolver,
        cancel: threading.Event | None,
        notes: Sequence[str],
    ) -> None:
        try:
            state = store.status()
            task_id = state["run_id"]
            run = Run(
                task_id,
                update_status_cb,
                total=state["total_steps"],
                resolver=resolver,
                cancel=cancel,
                done=store.done_count(),
                store=store,
                project=store.project,
                versions=self._prepare(store, resolver, notes),
            )
            runner = self._run_cloud if state["mode"] == MODE_CLOUD else self._run_local
            try:
                runner(run)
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
            except UnloadFailed as e:
                store.set_status(RUN_ERROR, error=str(e), error_kind="unload_failed")
                raise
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
    def _prepare(
        store: Store, resolver: ProviderResolver, notes: Sequence[str]
    ) -> dict:
        """Records the engines, the sizes of the models and the warnings of the
        servers once per execution.

        Returns:
            dict: The server version by provider id.
        """
        project = store.project
        versions = {}
        warnings = list(notes)
        for record in project.providers:
            provider = resolver.get(record.id)
            version = provider.get_version()
            store.set_runtime(
                record.id, getattr(provider, "runtime_name", None), version
            )
            versions[record.id] = version
            warnings += [f"{record.id}: {note}" for note in provider.warnings()]
        store.set_warnings(warnings)

        sizes_by_provider = {
            pid: resolver.get(pid).get_model_sizes()
            for pid in {c.provider for c in project.candidates}
        }
        for candidate in project.candidates:
            sizes = sizes_by_provider[candidate.provider]
            store.upsert_model(
                candidate.provider,
                candidate.model,
                size_bytes=sizes.get(candidate.model) or None,
            )
        return versions

    def _run_local(self, run: Run) -> None:
        """A, B, C and D strictly one after another, one model in VRAM at a time."""
        make_references(run)
        skipped: list[tuple[str, str]] = []
        for candidate in run.project.candidates:
            answer_candidate(
                run,
                candidate,
                on_answer=lambda qid, _aid, status, label=candidate.label: (
                    skipped.append((label, qid))
                    if status == STATUS_GENERATION_ERROR
                    else None
                ),
            )

        # One load per judge. The summary judge goes last: grading and the
        # summary share its load.
        judges = sorted(
            run.project.judges, key=lambda j: j.id == run.project.summary_judge
        )
        for position, judge in enumerate(judges, 1):
            with loaded(run.client(judge.provider), judge.model):
                grade_answers(run, judge)
                if position == len(judges):
                    for label, qid in skipped * len(judges):
                        run.advance(PHASE_GRADING, label, qid)
                    summarize(run)

    def _run_cloud(self, run: Run) -> None:
        """Judge calls run in a pool while the candidates generate one by one."""
        pool = ThreadPoolExecutor(max_workers=run.execution.workers)
        try:
            references = {
                question.id: pool.submit(make_reference, run, question)
                for question in run.store.pending_references()
            }
            gradings = []

            def submit_grade(
                reference: Future | None, judge: Judge, answer_id: str
            ) -> None:
                gradings.append(
                    pool.submit(self._grade_after, reference, run, judge, answer_id)
                )

            # Answers saved before a stop: grade what is still ungraded.
            for item in run.store.pending_grades():
                submit_grade(
                    references.get(item["question_id"]),
                    run.project.judge_by_id(item["judge_id"]),
                    item["answer_id"],
                )

            for candidate in run.project.candidates:

                def on_answer(
                    question_id: str,
                    answer_id: str,
                    status: str,
                    label: str = candidate.label,
                ) -> None:
                    ref = references.get(question_id)
                    if status == STATUS_GENERATION_ERROR:
                        gradings.extend(
                            pool.submit(self._skip_after, ref, run, label, question_id)
                            for _ in run.project.judges
                        )
                    else:
                        for judge in run.project.judges:
                            submit_grade(ref, judge, answer_id)

                answer_candidate(run, candidate, on_answer=on_answer)

            # Surface any exception raised in a worker thread.
            for future in [*references.values(), *gradings]:
                future.result()
        except BaseException:
            pool.shutdown(wait=True, cancel_futures=True)
            raise
        pool.shutdown(wait=True)

        summarize(run)

    @staticmethod
    def _grade_after(
        reference: Future | None, run: Run, judge: Judge, answer_id: str
    ) -> None:
        """Waits for the question's reference, then grades (cloud mode)."""
        if reference is not None:
            reference.result()
        grade_answer(run, judge, answer_id)

    @staticmethod
    def _skip_after(
        reference: Future | None, run: Run, label: str, question_id: str
    ) -> None:
        """Waits for the question's reference, then counts a skipped grading."""
        if reference is not None:
            reference.result()
        run.advance(PHASE_GRADING, label, question_id)
