"""The saved runs on disk.

The one place that knows where a run lives and the one rule for what a run id
is. A run is one self-contained file, `<id>.sqlite`, read through its `Store`.
"""

import os
import re

from core.snapshot import build_snapshot
from core.store import DB_SUFFIX, Store, StoreError, run_path

from .errors import ApiError

_RUN_ID_RE = re.compile(r"run_[A-Za-z0-9_-]+")

NOT_FOUND = "Results not found or not ready"


class RunStore:
    """Reads, names and deletes the runs in the history directory.

    Attributes:
        history_dir (str): Where the run files are. It is resolved on every
            call, so a relative path follows the working directory.
    """

    def __init__(self, history_dir: str):
        self.history_dir = history_dir

    def path(self, task_id) -> str | None:
        """The file of a run, or None if the id is not a run id.

        The id must look like run_<tag>_<date>_<time>, and the resolved path
        must stay inside the history directory.
        """
        if not isinstance(task_id, str) or not _RUN_ID_RE.fullmatch(task_id):
            return None
        base = os.path.realpath(self.history_dir)
        path = os.path.realpath(run_path(base, task_id))
        if not path.startswith(base + os.sep):
            return None
        return path

    def file(self, task_id) -> str:
        """Like `path`, but an id that is not a run id is an error.

        Raises:
            ApiError: 400, Invalid task_id.
        """
        path = self.path(task_id)
        if path is None:
            raise ApiError("Invalid task_id", 400)
        return path

    def ids(self) -> list[str]:
        """The ids of the run files in the history directory (not every one
        is readable)."""
        if not os.path.isdir(self.history_dir):
            return []
        names = (
            name.removesuffix(DB_SUFFIX)
            for name in os.listdir(self.history_dir)
            if name.endswith(DB_SUFFIX)
        )
        return sorted(name for name in names if _RUN_ID_RE.fullmatch(name))

    def open(self, task_id) -> Store | None:
        """A read-only store of a run, or None if the id is not a run id or the
        file does not hold a run of this format. The caller closes it."""
        path = self.path(task_id)
        if path is None:
            return None
        try:
            return Store.open(path, readonly=True)
        except StoreError:
            return None

    def summary(self, task_id) -> dict | None:
        """What a listing needs, without reading any answer.

        Returns:
            dict | None: status, progress, title (the name the run was given, or
                None), judge_model, judge_provider, candidates (model names),
                models, questions; None for anything that is not a run.
        """
        store = self.open(task_id)
        if store is None:
            return None
        try:
            state = store.status()
            project = store.project
            return {
                "status": state["status"],
                "progress": {
                    "done": store.done_count(),
                    "total": state["total_steps"],
                },
                "title": state["title"],
                "judge_model": ", ".join(j.model for j in project.judges),
                "judge_provider": project.judges[0].provider if project.judges else "",
                "candidates": [c.model for c in project.candidates],
                "models": len(project.candidates),
                "questions": len(project.questions),
            }
        finally:
            store.close()

    def read(self, task_id) -> dict | None:
        """The snapshot of a run (see `build_snapshot`), or None."""
        store = self.open(task_id)
        if store is None:
            return None
        try:
            return build_snapshot(store)
        finally:
            store.close()

    def load(self, task_id) -> dict:
        """The snapshot of a run.

        Raises:
            ApiError: 400 for an invalid id, 404 for a missing run.
        """
        self.file(task_id)
        data = self.read(task_id)
        if data is None:
            raise ApiError(NOT_FOUND, 404)
        return data

    def set_title(self, task_id, title: str) -> None:
        """Names a run. An empty title restores the default name.

        Raises:
            ApiError: 400 for an invalid id, 404 for a missing run.
        """
        path = self.file(task_id)
        try:
            store = Store.open(path)
        except StoreError:
            raise ApiError(NOT_FOUND, 404) from None
        try:
            store.set_title(title)
        finally:
            store.close()

    def delete(self, task_id) -> None:
        """Removes the file of a run.

        Raises:
            ApiError: 400 for an invalid id, 404 for a missing run.
        """
        path = self.file(task_id)
        if not os.path.isfile(path):
            raise ApiError(NOT_FOUND, 404)
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(path + suffix):
                os.remove(path + suffix)

    def open_for_edit(self, task_id) -> Store:
        """A store of a run that can be written, for an edit. The caller closes it.

        Raises:
            ApiError: 400 for an invalid id, 404 for a missing run.
        """
        path = self.file(task_id)
        try:
            return Store.open(path)
        except StoreError:
            raise ApiError(NOT_FOUND, 404) from None
