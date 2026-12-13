"""The settings screen: server-level values and the registry the UI builds from."""

from flask import Blueprint, jsonify

from core.server_settings import InvalidSettings
from core.settings import describe

from .errors import ApiError
from .services import Services, get_services
from .validation import json_object

bp = Blueprint("server_settings", __name__)


def _view(svc: Services) -> dict:
    saved = svc.settings_store.load()
    return {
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
        Response: execution (the saved timeout and workers, null when not saved)
            and registry (every setting with its scope, type, default, bounds,
            label, description and level, "run" or "server").
    """
    return jsonify(_view(get_services())), 200


@bp.put("/api/settings")
def put_settings():
    """Saves timeout_s and workers; a missing or null one is cleared.

    Returns:
        Response: The settings as in GET, or 400 with the reason, or 409 while a
            run is in progress.
    """
    svc = get_services()
    data = json_object()
    _refuse_during_a_run(svc)
    try:
        svc.settings_store.save(data.get("timeout_s"), data.get("workers"))
    except InvalidSettings as e:
        raise ApiError(str(e)) from e
    return jsonify(_view(svc)), 200


@bp.delete("/api/settings")
def delete_settings():
    """Forgets every saved value: the defaults apply again."""
    svc = get_services()
    _refuse_during_a_run(svc)
    svc.settings_store.delete()
    return jsonify(_view(svc)), 200
