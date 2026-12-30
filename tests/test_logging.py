"""
Tests of the logging pipeline.
"""

import json
import logging
import runpy
from pathlib import Path

import pytest
import structlog

from core.logging import AccessFilter, configure_logging, redact

ROOT = Path(__file__).parent.parent


def _json_lines(capsys, monkeypatch):
    monkeypatch.setenv("LMAO_LOG_FORMAT", "json")
    configure_logging()
    capsys.readouterr()

    def read():
        return [json.loads(line) for line in capsys.readouterr().err.splitlines()]

    return read


def test_json_mode_emits_one_line_per_record(capsys, monkeypatch):
    read = _json_lines(capsys, monkeypatch)

    structlog.stdlib.get_logger("lmao.a").warning("unload_failed", model="m\nx")
    logging.getLogger("gunicorn.error").info("Listening at: %s", "x")

    first, second = read()
    assert first["event"] == "unload_failed"
    assert first["level"] == "warning"
    assert first["logger"] == "lmao.a"
    assert first["model"] == "m\nx"
    assert first["timestamp"]
    assert second["event"] == "Listening at: x"


def test_text_mode_is_not_json(capsys):
    capsys.readouterr()

    structlog.stdlib.get_logger("lmao.a").warning("unload_failed", model="m")

    [line] = capsys.readouterr().err.splitlines()
    assert "unload_failed" in line and "model=m" in line
    with pytest.raises(ValueError):
        json.loads(line)


def test_an_unknown_format_is_refused(monkeypatch):
    monkeypatch.setenv("LMAO_LOG_FORMAT", "xml")

    with pytest.raises(ValueError, match="LMAO_LOG_FORMAT"):
        configure_logging()


def test_configuring_twice_does_not_log_twice(capsys):
    configure_logging()
    configure_logging()
    capsys.readouterr()

    logging.getLogger("gunicorn.error").warning("once")

    assert capsys.readouterr().err.count("once") == 1


def test_redact_masks_secret_keys_and_omits_bodies():
    event = redact(
        None,
        "info",
        {
            "api_key": "k1",
            "Authorization": "k2",
            "access_token": "k3",
            "password": "k4",
            "LMAO_SECRET_X": "k5",
            "secret_key": "k7",
            "headers": {"x-api-key": "k6"},
            "prompt": "private",
            "response_text": "private",
            "output_tokens": 7,
        },
    )

    assert not any(f"k{i}" in str(event) for i in range(1, 8))
    assert "private" not in str(event)
    assert event["output_tokens"] == 7


@pytest.mark.parametrize(
    "text",
    [
        "Bearer abc.def",
        "Authorization: Basic abc.def",
        '{"api_key": "abc.def"}',
        "GET /x?token=abc.def",
        "Incorrect key sk-abc.defghijk".replace(".", ""),
        "http://user:abc.def@host/v1",
    ],
)
def test_redact_masks_secrets_inside_text(text):
    event = redact(None, "info", {"event": text, "error": ValueError(text)})

    assert "abc" not in str(event)


def test_tracebacks_are_redacted(capsys, monkeypatch):
    read = _json_lines(capsys, monkeypatch)

    try:
        raise RuntimeError("Bearer abc123")
    except RuntimeError:
        logging.getLogger("lmao.a").exception("failed")

    [line] = read()
    assert "RuntimeError" in line["exception"]
    assert "abc123" not in line["exception"]


def _access(path, status):
    atoms = {"m": "GET", "U": path, "s": status, "M": 3, "q": "token=abc123"}
    logging.getLogger("gunicorn.access").info("%(U)s", atoms)


def test_access_log_drops_healthy_checks_only(capsys, monkeypatch):
    read = _json_lines(capsys, monkeypatch)

    _access("/health", "200")
    _access("/static/css/app.css", "200")
    _access("/static/css/app.css", "304")
    _access("/static/missing.js", "404")
    _access("/health", "500")
    _access("/api/runs", "200")

    missing, failed, listed = read()
    assert (missing["path"], missing["status"]) == ("/static/missing.js", 404)
    assert (failed["path"], failed["status"]) == ("/health", 500)
    assert listed["event"] == "request"
    assert listed["method"] == "GET"
    assert listed["duration_ms"] == 3
    assert "abc123" not in str(listed)


def test_access_filter_keeps_other_records():
    record = logging.makeLogRecord({"msg": "plain"})

    assert AccessFilter().filter(record)


def test_the_gunicorn_logger_uses_the_shared_pipeline(capsys, monkeypatch):
    from gunicorn.config import Config

    monkeypatch.setenv("LMAO_LOG_FORMAT", "json")
    settings = runpy.run_path(str(ROOT / "gunicorn.conf.py"))
    cfg = Config()
    cfg.set("accesslog", settings["accesslog"])
    capsys.readouterr()

    settings["logger_class"](cfg).info("Starting")

    out, err = capsys.readouterr()
    assert out == ""
    assert json.loads(err)["event"] == "Starting"
