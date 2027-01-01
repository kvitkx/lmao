"""
Global pytest fixtures for the Local Model Assessment Operator.
"""

import pytest
from payloads import judged

from api import create_app
from core.form import build_project
from core.logging import configure_logging
from core.project import Provider
from core.store import Store, run_path

PROVIDERS = {
    "local": Provider("local", "ollama", "http://localhost:11434"),
    "remote": Provider("remote", "openai_compat", "https://api.example.com/v1"),
}


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    """Runs every test in an empty working directory, with no provider that the
    environment would supply.

    The app and the pipeline read and write the relative ``data/`` folder.
    """
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)
    monkeypatch.delenv("LLAMACPP_BASE_URL", raising=False)
    monkeypatch.delenv("LMAO_LOG_FORMAT", raising=False)
    configure_logging()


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
def local(services):
    """The Ollama of the tests, connected: a run can name it."""
    services.providers.add("local", "ollama", "http://localhost:11434")


@pytest.fixture
def remote(services):
    """An OpenAI-compatible API with a key, connected and confirmed."""
    services.providers.add(
        "remote", "openai_compat", "https://api.example.com/v1", key="sk-secret-1234"
    )
    services.providers.confirm("remote")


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
        judge_provider="local",
        status=None,
    ):
        cases = [{"question": f"Q{i}"} for i in range(1, questions + 1)]
        if tag is not None:
            cases[0]["tag"] = tag
        project = build_project(
            judged(
                {
                    "judge_provider": judge_provider,
                    "judge": judge,
                    "candidate_provider": "local",
                    "candidates": list(models),
                    "test_cases": cases,
                }
            ),
            PROVIDERS,
        )
        store = Store.create(
            run_path(history, task_id),
            project,
            run_id=task_id,
            mode="local" if judge_provider == "local" else "cloud",
            durable=False,
        )
        if status:
            store.set_status(status)
        opened.append(store)
        return store

    yield make
    for store in opened:
        store.close()
