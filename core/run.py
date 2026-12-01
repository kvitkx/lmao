"""The live state of one evaluation run.

Holds what every phase shares: the step keys, the progress, the stop flag, the
event emitter and the two providers of the run. No I/O and no model calls: the
callback and the providers are given.
"""

import threading
import time
from collections.abc import Callable

from .provider import Providers

PHASE_REFERENCE = "reference"
PHASE_ANSWER = "answer"
PHASE_GRADING = "grading"
PHASE_SUMMARY = "summary"

# Tokens of an answer in progress reach the stream in batches this far apart.
TOKEN_BATCH_SEC = 0.1


class RunCancelled(Exception):
    """Raised between two steps when the run was asked to stop."""


def step_key(phase: str, model: str | None = None, question: str | None = None) -> str:
    """The id of a step. Same shape as the key of the rows in the UI."""
    return f"{phase}:{model or ''}:{question or ''}"


class TokenBatch:
    """Gathers the tokens of one answer into a few events.

    One event per token would flood the stream: the text is sent once
    `interval` seconds have passed since the last send, and `flush` sends
    what is left.
    """

    def __init__(self, send: Callable[[str], None], interval: float = TOKEN_BATCH_SEC):
        self.send = send
        self.interval = interval
        self.parts: list[str] = []
        self.last = time.monotonic()

    def push(self, text: str) -> None:
        self.parts.append(text)
        if time.monotonic() - self.last >= self.interval:
            self.flush()

    def flush(self) -> None:
        if not self.parts:
            return
        text = "".join(self.parts)
        self.parts = []
        self.last = time.monotonic()
        self.send(text)


class Run:
    """Progress, stop flag and event emitter of one evaluation run.

    Cloud mode reports from several threads, so the finished steps and the
    callback sit behind one lock and events stay in the same order as the
    progress.

    Attributes:
        providers (Providers): The candidate and the judge provider of the run.
        finished (set[str]): Keys of the finished steps. A resumed run starts
            with the keys of the saved run.
        store (Store): The store of the run: every result is saved there
            before its step is reported. None in tests of the bare state.
        project (Project): The definition of the run.
        versions (dict): Server version by provider id, written on every call.
    """

    def __init__(
        self,
        task_id: str,
        callback: Callable,
        total: int,
        providers: Providers,
        cancel: threading.Event | None = None,
        finished=(),
        on_step: Callable | None = None,
        store=None,
        project=None,
        versions: dict | None = None,
    ):
        self.task_id = task_id
        self.callback = callback
        self.total = total
        self.providers = providers
        self.cancel = cancel or threading.Event()
        self.finished = set(finished)
        self.on_step = on_step
        self.store = store
        self.project = project
        self.versions = versions or {}
        self.project_questions = (
            {q.id: q for q in project.questions} if project is not None else {}
        )
        self._lock = threading.Lock()

    @property
    def done(self) -> int:
        return len(self.finished)

    def check(self) -> None:
        """Called between steps: stops the run if it was asked to stop."""
        if self.cancel.is_set():
            raise RunCancelled()

    def is_done(self, phase: str, model=None, question=None) -> bool:
        return step_key(phase, model, question) in self.finished

    def advance(self, phase: str, model=None, question=None) -> None:
        """Marks one step as finished without an event (a skipped step)."""
        with self._lock:
            self.finished.add(step_key(phase, model, question))

    def emit(self, event_type, phase, model=None, question=None, **extra) -> None:
        """Pushes an event carrying the phase, model, question and progress."""
        with self._lock:
            self._send(event_type, phase, model, question, extra)

    def complete(self, event_type, phase, model=None, question=None, **extra) -> None:
        """Marks one step as finished, saves the run and reports a single update.

        The run is saved first, so the UI is never ahead of the disk.
        """
        with self._lock:
            self.finished.add(step_key(phase, model, question))
            if self.on_step:
                self.on_step()
            self._send(event_type, phase, model, question, extra)

    def _send(self, event_type, phase, model, question, extra) -> None:
        self.callback(
            self.task_id,
            {
                "type": event_type,
                "phase": phase,
                "model": model,
                "question": question,
                "progress": {"done": self.done, "total": self.total},
                **extra,
            },
        )
