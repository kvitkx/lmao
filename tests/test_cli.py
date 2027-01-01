"""Invariant, contract, lock, and live-renderer tests for the headless CLI."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import cli
from cli_render import LiveState, clean, display_width, render
from core.errors import LockBusy, ValidationError
from core.events import make_event, new_run_id
from core.export import build_export
from core.lock import RunnerLock, lock_path
from core.project import parse_project
from core.records import Selection
from core.runner import resolve_run_ref
from core.store import Store

REPO_ROOT = Path(__file__).resolve().parent.parent
CLI_PATH = str(REPO_ROOT / "cli.py")
SUB_ENV = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}


def _minimal_project_text(*, extra_lines: list[str] | None = None) -> str:
    lines = [
        '{"type":"lmao","format":2}',
        '{"type":"provider","id":"local","kind":"ollama"}',
        '{"type":"judge","provider":"local","model":"j"}',
        '{"type":"judging","reference":"judge","summary":"judge"}',
        '{"type":"candidate","id":"c1","provider":"local","model":"m"}',
        '{"type":"question","id":"q1","question":"hi"}',
    ]
    if extra_lines:
        lines.extend(extra_lines)
    return "\n".join(lines) + "\n"


def test_import_cli_does_not_load_flask_or_fpdf():
    code = (
        "import sys, cli; "
        "assert 'flask' not in sys.modules; "
        "assert 'fpdf' not in sys.modules"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=REPO_ROOT,
        env=SUB_ENV,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize("fmt", ["json", "jsonl", "csv", "markdown", "sqlite"])
def test_non_pdf_export_does_not_load_fpdf(tmp_path, fmt):
    db = tmp_path / "r1.sqlite"
    store = Store.create(
        str(db),
        parse_project(_minimal_project_text()),
        run_id="r1",
        mode="local",
        durable=False,
    )
    try:
        build_export(store, fmt, Selection())
    finally:
        store.close()
    assert "fpdf" not in sys.modules


def test_cli_argparse_error_emits_json_envelope():
    proc = subprocess.run(
        [sys.executable, CLI_PATH, "run"], capture_output=True, text=True
    )
    assert proc.returncode == 2
    payload = json.loads(proc.stdout.strip())
    assert payload["status"] == "error"
    assert payload["error"]["code"] == "usage"
    assert proc.stderr.strip()


def test_cli_validate_missing_file_returns_invalid_envelope(tmp_path):
    missing = tmp_path / "nope.jsonl"
    proc = subprocess.run(
        [sys.executable, CLI_PATH, "validate", str(missing)],
        cwd=REPO_ROOT,
        env=SUB_ENV,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 2
    payload = json.loads(proc.stdout.strip())
    assert payload["status"] == "invalid"
    assert payload["errors"]


def test_cli_export_stdout_rejects_pdf_format():
    proc = subprocess.run(
        [sys.executable, CLI_PATH, "export", "r1", "-f", "pdf", "--out-dir", "-"],
        cwd=REPO_ROOT,
        env=SUB_ENV,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 2
    payload = json.loads(proc.stdout.strip())
    assert payload["status"] == "error"
    assert payload["error"]["code"] == "usage"


def test_cli_validate_cloud_and_env_errors(tmp_path, monkeypatch):
    monkeypatch.delenv("LMAO_SECRET_TEST_MISSING", raising=False)
    project = tmp_path / "cloud.jsonl"
    project.write_text(
        "\n".join(
            [
                '{"type":"lmao","format":2}',
                '{"type":"provider","id":"api","kind":"openai_compat",'
                '"base_url":"https://api.example.com/v1",'
                '"auth":{"env":"LMAO_SECRET_TEST_MISSING"}}',
                '{"type":"judge","provider":"api","model":"gpt-4o"}',
                '{"type":"judging","reference":"judge","summary":"judge"}',
                '{"type":"candidate","id":"c1","provider":"api","model":"gpt-4o-mini"}',
                '{"type":"question","id":"q1","question":"hi"}',
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [sys.executable, CLI_PATH, "validate", str(project)],
        cwd=REPO_ROOT,
        env=SUB_ENV,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 2
    payload = json.loads(proc.stdout.strip())
    assert payload["status"] == "invalid"
    assert payload["requires_cloud"] is True
    assert len(payload["errors"]) >= 2


def test_resolve_run_ref_id_and_path(tmp_path):
    history = tmp_path / "history"
    history.mkdir()
    db = history / "20261224-010203-abcd.sqlite"
    db.write_bytes(b"")
    rid, path = resolve_run_ref("20261224-010203-abcd", str(tmp_path))
    assert rid == "20261224-010203-abcd"
    assert path == os.path.abspath(str(db))
    rid2, path2 = resolve_run_ref(str(db), str(tmp_path))
    assert rid2 == rid and path2 == path
    with pytest.raises(ValidationError):
        resolve_run_ref("missing-run", str(tmp_path))


def test_events_table_persists_only_persistent_events(tmp_path):
    db = tmp_path / "ev.sqlite"
    store = Store.create(
        str(db),
        parse_project(_minimal_project_text()),
        run_id="r1",
        mode="local",
        durable=False,
    )
    try:
        assert store.append_event(make_event("r1", "heartbeat")) is None
        assert store.append_event(make_event("r1", "task_progress", tokens=3)) is None
        s1 = store.append_event(make_event("r1", "run_started", project="p"))
        s2 = store.append_event(make_event("r1", "run_completed"))
        assert s1 == 1 and s2 == 2
        assert [e["type"] for e in store.events()] == ["run_started", "run_completed"]
        assert store.mark_stopped_if_running() is True
        assert store.mark_stopped_if_running() is False
    finally:
        store.close()


def test_new_run_id_format():
    rid = new_run_id()
    assert len(rid) == 20 and rid[8] == "-" and rid[15] == "-"


def test_runner_lock_contention_and_kill_release(tmp_path):
    lp = lock_path(str(tmp_path))
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys, time; from core.lock import RunnerLock; "
            "lock = RunnerLock(sys.argv[1]).__enter__(); "
            "print('LOCKED', flush=True); time.sleep(30)",
            lp,
        ],
        cwd=REPO_ROOT,
        env=SUB_ENV,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert proc.stdout is not None
    assert proc.stdout.readline().strip() == "LOCKED"
    try:
        with RunnerLock(lp):
            pytest.fail("Expected LockBusy")
    except LockBusy as exc:
        assert str(proc.pid) in str(exc)
    finally:
        proc.kill()
        proc.wait()
    with RunnerLock(lp):
        pass


@pytest.mark.parametrize("cols,rows", [(60, 12), (80, 24), (120, 40)])
def test_live_render_bounds_and_sanitization(cols, rows):
    st = LiveState()
    st.apply(
        {
            "v": 1,
            "run_id": "20261224-012500-a1b2",
            "type": "run_started",
            "project": "Test\x1b[31mRed 中文",
            "models": [f"model-{i}" for i in range(10)],
            "questions": [f"q{i + 1}" for i in range(100)],
            "totals": {"reference": 100, "answers": 1000, "grading": 1000},
        }
    )
    st.apply(
        {
            "v": 1,
            "type": "cell",
            "model": "model-0",
            "question": "q1",
            "state": "gen_error",
        }
    )
    lines = render(
        st, cols, rows, now=st.started_at + 10.0, ascii_mode=True, color=False
    )
    assert len(lines) <= rows
    for line in lines:
        assert "\x1b" not in line
        assert display_width(line) <= cols - 1
    assert "\x1b" not in clean("ok\x1b[31mbad")
    assert display_width("中文") == 4
    assert cli.EXIT_LOCK_BUSY == 4
