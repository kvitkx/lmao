"""
Global pytest fixtures for the Local Model Assessment Operator.
"""

import os

import pytest

from api import create_app
from core.project import build_project
from core.store import Store


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    """Runs every test in an empty working directory.

    The app and the pipeline read and write the relative ``data/`` folder.
    """
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def app():
    """Yields a fresh Flask application, with its own services, for testing."""
    app = create_app()
    # Set Flask to testing mode to disable error catching during request handling
    # so that you get better error reports when performing test requests.
    app.config.update(
        {
            "TESTING": True,
        }
    )
    yield app


@pytest.fixture
def services(app):
    """The objects the app shares: registry, run store, clients, connection."""
    return app.extensions["lmao"]


@pytest.fixture
def registry(services):
    """The live state of the runs of the app."""
    return services.registry


@pytest.fixture
def client(app):
    """A test client for the app."""
    return app.test_client()


@pytest.fixture
def runner(app):
    """A test runner for the app's Click commands."""
    return app.test_cli_runner()


@pytest.fixture
def make_run():
    """Creates a saved run on disk and returns its open store."""
    opened = []

    def make(
        task_id="run_x_20260101_000000",
        *,
        history="data/history",
        judge="j",
        models=("m",),
        questions=1,
        tag=None,
        judge_provider="ollama",
        status=None,
    ):
        cases = [{"question": f"Q{i}"} for i in range(1, questions + 1)]
        if tag is not None:
            cases[0]["tag"] = tag
        project = build_project(
            {
                "judge": judge,
                "candidates": list(models),
                "judge_provider": judge_provider,
                "test_cases": cases,
            },
            openai_url="https://api.example.com/v1",
        )
        store = Store.create(
            os.path.join(history, task_id),
            project,
            run_id=task_id,
            mode="local" if judge_provider == "ollama" else "cloud",
            durable=False,
        )
        if status:
            store.set_status(status)
        opened.append(store)
        return store

    yield make
    for store in opened:
        store.close()
