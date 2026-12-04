"""The settings screen: server-level values and the registry the UI builds from."""

import os
import time
from urllib.parse import urlsplit, urlunsplit

from flask import Blueprint, jsonify

from core.ollama_client import BASE_URL_ENV, DEFAULT_BASE_URL
from core.server_settings import InvalidSettings, effective_ollama_url
from core.settings import describe

from .errors import ApiError
from .services import Services, get_services
from .validation import json_object

bp = Blueprint("server_settings", __name__)


def _redact_env_url(raw: str | None) -> str | None:
    if not raw:
        return None
    try:
        parts = urlsplit(raw.strip())
    except ValueError:
        return "***"
    if not parts.scheme or not parts.netloc:
        return "***"
    if parts.username is None and parts.password is None:
        return urlunsplit(parts)
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    netloc = f"{host}:{parts.port}" if parts.port is not None else host
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def _view(svc: Services) -> dict:
    saved = svc.settings_store.load()
    return {
        "ollama": {
            "base_url": svc.ollama.base_url,
            "saved": saved["ollama_base_url"],
            "env": BASE_URL_ENV,
            "env_value": _redact_env_url(os.environ.get(BASE_URL_ENV)),
            "default": DEFAULT_BASE_URL,
        },
        "execution": {"timeout_s": saved["timeout_s"], "workers": saved["workers"]},
        "registry": describe(),
    }


def _refuse_during_a_run(svc: Services) -> None:
    if svc.registry.active_id():
        raise ApiError("A run is in progress: wait for it to finish.", 409)


@bp.get("/api/settings")
def get_settings():
    """Returns the server-level settings and the settings registry.

    Returns:
        Response: ollama (the URL in use, the saved one, the environment variable
            and its value, the default), execution (the saved timeout and
            workers, null when not saved) and registry (every setting with its
            scope, type, default, bounds, label, description and level, "run" or
            "server").
    """
    return jsonify(_view(get_services())), 200


@bp.put("/api/settings")
def put_settings():
    """Saves ollama_base_url, timeout_s and workers; a missing or null one is
    cleared. The Ollama client switches to the new URL at once.

    Returns:
        Response: The settings as in GET, or 400 with the reason, or 409 while a
            run is in progress.
    """
    svc = get_services()
    data = json_object()
    _refuse_during_a_run(svc)
    try:
        saved = svc.settings_store.save(
            data.get("ollama_base_url"), data.get("timeout_s"), data.get("workers")
        )
    except InvalidSettings as e:
        raise ApiError(str(e)) from e
    svc.ollama.base_url = effective_ollama_url(saved["ollama_base_url"])
    return jsonify(_view(svc)), 200


@bp.delete("/api/settings")
def delete_settings():
    """Forgets every saved value: the environment and the defaults apply again."""
    svc = get_services()
    _refuse_during_a_run(svc)
    svc.settings_store.delete()
    svc.ollama.base_url = effective_ollama_url(None)
    return jsonify(_view(svc)), 200


@bp.post("/api/settings/test")
def check_settings():
    """Asks the Ollama in use for its version and its models.

    Returns:
        Response: ok, ms, version, models (how many) and url.
    """
    svc = get_services()
    started = time.monotonic()
    version = svc.ollama.get_version()
    models = svc.ollama.get_models() if version is not None else []
    return jsonify(
        {
            "ok": version is not None,
            "ms": round((time.monotonic() - started) * 1000),
            "version": version,
            "models": len(models),
            "url": svc.ollama.base_url,
        }
    ), 200
