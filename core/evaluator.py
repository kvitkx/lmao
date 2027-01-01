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
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from typing import NamedTuple

from .candidate import answer_candidate
from .checkpoint import (
    DATA_DIR,
    RUN_AWAITING_REVIEW,
    RUN_COMPLETED,
    RUN_ERROR,
    RUN_RUNNING,
    RUN_STOPPED,
)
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


class JudgeQueue(NamedTuple):
    """Where the calls of one judge wait.

    Attributes:
        group (str | None): The hardware of an exclusive judge. Judges of one
            group are served one at a time. None for a parallel judge.
        held (bool): Whether the judge shares that hardware with a candidate, so
            it waits until the candidates have answered.
    """

    group: str | None = None
    held: bool = False


def judge_queues(
    judges: Mapping[str, tuple[ProviderRecord, str]],
    candidates: Iterable[ProviderRecord],
) -> dict[str, JudgeQueue]:
    """The queue of every judge.

    Args:
        judges (Mapping): Judge id to its provider record and model.
        candidates (Iterable): The provider record of every candidate.
    """
    answering = {
        placement(r.kind, locate(r.base_url, r.url_source), lane=r.lane).group
        for r in candidates
    }
    queues = {}
    for judge_id, (record, model) in judges.items():
        placed = placement(
            record.kind,
            locate(record.base_url, record.url_source),
            model,
            record.lane,
        )
        if placed.lane == EXCLUSIVE:
            queues[judge_id] = JudgeQueue(placed.group, placed.group in answering)
        else:
            queues[judge_id] = JudgeQueue()
    return queues


def run_mode(queues: Mapping[str, JudgeQueue]) -> str:
    """`local` when every judge waits for the candidates, and so does a run
    without a judge. Else `cloud`: some judge grades while they answer."""
    waits = all(q.held for q in queues.values())
    return MODE_LOCAL if waits else MODE_CLOUD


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
        queues: Mapping[str, JudgeQueue] | None = None,
        skip_review: bool = False,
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
            queues (Mapping, optional): See `judge_queues`. Without it, every
                judge of a cloud run is parallel.
            skip_review (bool): Skip the human sample instead of ending the run
                as `awaiting_review`.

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
        self._run(store, update_status_cb, resolver, cancel, notes, queues, skip_review)

    def resume_evaluation(
        self,
        task_id: str,
        update_status_cb: Callable,
        resolver: ProviderResolver,
        cancel: threading.Event | None = None,
        notes: Sequence[str] = (),
        queues: Mapping[str, JudgeQueue] | None = None,
        skip_review: bool = False,
    ) -> None:
        """Continues a stopped or failed run from its saved results.

        Raises:
            StoreError: If the file does not hold a run of this format.
        """
        store = Store.open(run_path(self.history_dir, task_id), durable=self.durable)
        store.set_status(RUN_RUNNING)
        self._run(store, update_status_cb, resolver, cancel, notes, queues, skip_review)

    # --- orchestration ------------------------------------------------------

    def _run(
        self,
        store: Store,
        update_status_cb: Callable,
        resolver: ProviderResolver,
        cancel: threading.Event | None,
        notes: Sequence[str],
        queues: Mapping[str, JudgeQueue] | None,
        skip_review: bool,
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
                skip_review=skip_review,
            )
            # The queues describe the providers as they are now. A resumed run
            # can differ from the mode it was started in.
            mode = state["mode"] if queues is None else run_mode(queues)
            try:
                if mode == MODE_CLOUD:
                    self._run_cloud(run, queues or {})
                else:
                    self._run_local(run)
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

            if skip_review:
                # A run without a summary judge did not reach `summarize`.
                store.skip_reviews()
            if store.awaits_review():
                store.set_status(RUN_AWAITING_REVIEW)
                update_status_cb(
                    task_id,
                    {
                        "type": "review",
                        "review": store.review_progress(),
                        "progress": {"done": run.done, "total": run.total},
                    },
                )
                return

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

    def _run_cloud(self, run: Run, queues: Mapping[str, JudgeQueue]) -> None:
        """Judges grade while the candidates generate one by one.

        Parallel judges share a pool. Every exclusive hardware group has one
        worker. A judge that cannot take answers as they arrive is deferred: it
        grades in one load after the candidates. That is a judge on the hardware
        of a candidate, or one of several judges of a group.
        """
        project = run.project
        queue_of = {j.id: queues.get(j.id, JudgeQueue()) for j in project.judges}
        members = Counter(q.group for q in queue_of.values() if q.group)
        deferred = {
            judge_id
            for judge_id, queue in queue_of.items()
            if queue.group and (queue.held or members[queue.group] > 1)
        }
        pool = ThreadPoolExecutor(max_workers=run.execution.workers)
        serial = {group: ThreadPoolExecutor(max_workers=1) for group in members}
        executors = [pool, *serial.values()]

        def executor(judge_id: str) -> ThreadPoolExecutor:
            group = queue_of[judge_id].group
            return pool if group is None else serial[group]

        try:
            references = self._start_references(run, queue_of, deferred, executor)
            work: list[Future] = []

            def submit_grade(
                reference: Future | None, judge: Judge, answer_id: str
            ) -> None:
                work.append(
                    executor(judge.id).submit(
                        self._grade_after, reference, run, judge, answer_id
                    )
                )

            # Answers saved before a stop: grade what is still ungraded.
            for item in run.store.pending_grades():
                if item["judge_id"] not in deferred:
                    submit_grade(
                        references.get(item["question_id"]),
                        project.judge_by_id(item["judge_id"]),
                        item["answer_id"],
                    )

            for candidate in project.candidates:

                def on_answer(
                    question_id: str,
                    answer_id: str,
                    status: str,
                    label: str = candidate.label,
                ) -> None:
                    ref = references.get(question_id)
                    if status == STATUS_GENERATION_ERROR:
                        work.extend(
                            pool.submit(self._skip_after, ref, run, label, question_id)
                            for _ in project.judges
                        )
                        return
                    for judge in project.judges:
                        if judge.id not in deferred:
                            submit_grade(ref, judge, answer_id)

                answer_candidate(run, candidate, on_answer=on_answer)

            # The summary judge goes last, so it stays on the hardware longest.
            for judge in sorted(
                project.judges, key=lambda j: j.id == project.summary_judge
            ):
                if judge.id in deferred:
                    work.append(
                        executor(judge.id).submit(
                            self._grade_batch, set(references.values()), run, judge
                        )
                    )

            # Surface any exception raised in a worker thread.
            for future in [*references.values(), *work]:
                future.result()
        except BaseException:
            for each in executors:
                each.shutdown(wait=True, cancel_futures=True)
            raise
        for each in executors:
            each.shutdown(wait=True)

        if run.skip_review:
            run.store.skip_reviews()
        if project.summary_judge in deferred and not run.store.awaits_review():
            writer = project.judge_by_id(project.summary_judge)
            with loaded(run.client(writer.provider), writer.model):
                summarize(run)
        else:
            summarize(run)

    @staticmethod
    def _start_references(
        run: Run,
        queue_of: Mapping[str, JudgeQueue],
        deferred: set[str],
        executor: Callable[[str], ThreadPoolExecutor],
    ) -> dict[str, Future]:
        """Puts the references in the queue of their judge.

        A judge on the hardware of a candidate writes them all first, before a
        candidate is loaded.

        Returns:
            dict: Question id to the future its grades wait for.
        """
        pending = list(run.store.pending_references())
        judge_id = run.project.reference_judge
        if judge_id is not None and judge_id in deferred:
            if queue_of[judge_id].held:
                make_references(run)
                return {}
            batch = executor(judge_id).submit(make_references, run)
            return {question.id: batch for question in pending}
        if judge_id is None:
            # The rows need no model.
            for question in pending:
                make_reference(run, question)
            return {}
        queue = executor(judge_id)
        return {q.id: queue.submit(make_reference, run, q) for q in pending}

    @staticmethod
    def _grade_batch(references: set[Future], run: Run, judge: Judge) -> None:
        """Everything a deferred judge has to grade, under one load."""
        for reference in references:
            reference.result()
        if next(run.store.pending_grades(judge.id), None) is None:
            return
        with loaded(run.client(judge.provider), judge.model):
            grade_answers(run, judge)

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
