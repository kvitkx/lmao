"""The objects the endpoints share.

They are created once per app by `create_app` and read from
`app.extensions["lmao"]`, so nothing is a module global: a test builds an app
and gets its own state.
"""

import logging
import os
import threading
from collections.abc import Callable
from dataclasses import dataclass

from flask import current_app

from core.checkpoint import DATA_DIR
from core.evaluator import EvaluationPipeline
from core.legacy import migrate
from core.registry import Registry
from core.server_settings import SettingsStore

from .run_store import RunStore
from .tasks import TaskRegistry

_log = logging.getLogger(__name__)


def spawn_thread(target: Callable, *args) -> None:
    """Runs target(*args) in a daemon thread."""
    thread = threading.Thread(target=target, args=args)
    thread.daemon = True
    thread.start()


@dataclass
class Services:
    """Attributes:
    pipeline: Runs an evaluation.
    settings_store: The server-level settings of the settings screen.
    registry: The live state of the runs.
    runs: The saved runs on disk.
    providers: The provider registry (see `core.registry`).
    spawn: Starts a worker, spawn(target, *args). Tests replace it.
    """

    pipeline: EvaluationPipeline
    settings_store: SettingsStore
    registry: TaskRegistry
    runs: RunStore
    providers: Registry
    spawn: Callable[..., None] = spawn_thread


def build_services() -> Services:
    """The real objects: everything the server stores lives under DATA_DIR."""
    providers = Registry(DATA_DIR)
    for note in migrate(providers, DATA_DIR):
        _log.warning(note)
    pipeline = EvaluationPipeline()
    return Services(
        pipeline=pipeline,
        settings_store=SettingsStore(os.path.join(DATA_DIR, "settings.json")),
        registry=TaskRegistry(),
        runs=RunStore(pipeline.history_dir),
        providers=providers,
    )


def get_services() -> Services:
    """The services of the app that is handling the request."""
    return current_app.extensions["lmao"]
