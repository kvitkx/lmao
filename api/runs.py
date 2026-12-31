"""The saved runs: the archive, the results, export, rename and delete."""

from datetime import datetime

from flask import Blueprint, Response, jsonify, request

from core.checkpoint import RUN_RUNNING, RUN_STOPPED
from core.errors import ExportError
from core.export import EXTENSIONS, FORMATS, build_export, preview_export
from core.records import Selection, parse_selection
from core.store import Store

from .errors import ApiError
from .run_store import NOT_FOUND
from .services import get_services
from .validation import json_object

bp = Blueprint("runs", __name__)

MAX_TITLE_LENGTH = 80


def _parse_task_id(task_id: str) -> tuple[str, str]:
    """Splits run_{tag}_{YYYYMMDD}_{HHMMSS} into a readable tag and timestamp."""
    parts = task_id.split("_")
    if len(parts) < 4:
        return task_id, "Unknown"

    tag_name = "_".join(parts[1:-2]).replace("_", " ").title()
    date_str, time_str = parts[-2], parts[-1]
    try:
        moment = datetime.strptime(f"{date_str}_{time_str}", "%Y%m%d_%H%M%S")
    except ValueError:
        return tag_name, f"{date_str} {time_str}"
    return tag_name, moment.strftime("%Y-%m-%d %H:%M")


def _run_status(status: str) -> str:
    """The status of a saved run. A run that says "running" with no live task
    belongs to a server that died: it counts as stopped."""
    return RUN_STOPPED if status == RUN_RUNNING else status


@bp.get("/api/history")
def get_history():
    """Retrieves a list of all past evaluations stored on disk.

    Runs in another schema version (old format, corrupted files) are skipped.

    Returns:
        Response: A JSON list of historical run metadata, sorted by newest first.
    """
    svc = get_services()
    runs = []
    for task_id in svc.runs.ids():
        # The run in progress is shown on the running screen, not in the archive.
        if svc.registry.is_running(task_id):
            continue
        info = svc.runs.summary(task_id)
        if info is None:
            continue

        tag_name, timestamp = _parse_task_id(task_id)
        runs.append(
            {
                "task_id": task_id,
                "tag_name": info["title"] or tag_name,
                "timestamp": timestamp,
                "models_tested": info["models"],
                "questions_count": info["questions"],
                "judge_model": info["judge_model"],
                "status": _run_status(info["status"]),
                "progress": info["progress"],
            }
        )

    # Sort by task_id descending (newest first).
    runs.sort(key=lambda x: x["task_id"], reverse=True)
    return jsonify(runs), 200


@bp.get("/api/results/<task_id>")
def get_results(task_id: str):
    """Returns the saved results of a run together with its technical metrics.

    The body is the content of evaluation_results.json (questions_results with
    per-model answers and grades, plus the summary) and a `metrics` object keyed
    by model name. The client groups it per model or per question.

    Args:
        task_id (str): The unique identifier of the completed task.

    Returns:
        Response: A JSON object with the results and metrics.
    """
    return jsonify(get_services().runs.load(task_id)), 200


def _export_request(data: dict) -> tuple[str, Selection, str]:
    fmt = data.get("format")
    if not isinstance(fmt, str) or fmt not in FORMATS:
        raise ApiError(f"Unknown format. Use {', '.join(FORMATS)}.")
    theme = data.get("theme", "light")
    if theme not in ("light", "dark"):
        raise ApiError("Unknown theme. Use light or dark.")
    try:
        return fmt, parse_selection(data.get("include")), theme
    except ExportError as e:
        raise ApiError(str(e)) from e


def _open_saved(task_id: str) -> Store:
    """The read-only store of a run that is not in progress."""
    svc = get_services()
    svc.runs.file(task_id)
    if svc.registry.is_running(task_id):
        raise ApiError("The run is in progress.", 409)
    store = svc.runs.open(task_id)
    if store is None:
        raise ApiError(NOT_FOUND, 404)
    return store


@bp.route("/api/results/<task_id>/export", methods=["GET", "POST"])
def export_results(task_id: str):
    """Downloads a saved run as jsonl, csv, Markdown or SQLite. No key, ever.

    GET takes `?format=` and exports everything. POST takes
    {"format", "include"}: see `core.records.Selection` for the keys of
    `include`; a key that is missing is included. `theme` (`light`, the
    default, or `dark`) colors a PDF. SQLite is always the whole
    run file.

    Returns:
        Response: The file as an attachment, or a JSON error: 400 for a bad id,
            format or selection, 404 for a missing run, 409 while it runs.
    """
    data = request.args if request.method == "GET" else json_object()
    fmt, selection, theme = _export_request(data)
    store = _open_saved(task_id)
    try:
        export = build_export(store, fmt, selection, theme=theme)
    except ExportError as e:
        raise ApiError(str(e)) from e
    finally:
        store.close()

    response = Response(export.content, mimetype=FORMATS[fmt])
    # task_id is a valid run id, so it is safe in a header.
    response.headers["Content-Disposition"] = (
        f'attachment; filename="{task_id}.{EXTENSIONS[fmt]}"'
    )
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@bp.post("/api/results/<task_id>/export/preview")
def preview_results_export(task_id: str):
    """Describes an export: its first lines, size (none for pdf), counts and
    whether a jsonl file can be run. Takes the body of the POST export.

    Returns:
        Response: `core.export.preview_export` plus `filename`; errors as for
            the export.
    """
    fmt, selection, _ = _export_request(json_object())
    store = _open_saved(task_id)
    try:
        preview = preview_export(store, fmt, selection)
    except ExportError as e:
        raise ApiError(str(e)) from e
    finally:
        store.close()
    return jsonify({**preview, "filename": f"{task_id}.{EXTENSIONS[fmt]}"}), 200


@bp.delete("/api/results/<task_id>")
def delete_run(task_id: str):
    """Deletes a saved run. A run in progress cannot be deleted.

    Returns:
        Response: 200 with the task id; 400 for an invalid id, 404 for a
            missing run and 409 while the run is in progress.
    """
    svc = get_services()
    svc.runs.file(task_id)
    if svc.registry.is_running(task_id):
        raise ApiError("The run is in progress.", 409)

    svc.runs.delete(task_id)
    svc.registry.remove(task_id)
    return jsonify({"task_id": task_id}), 200


@bp.put("/api/results/<task_id>/title")
def rename_run(task_id: str):
    """Gives a saved run a name. An empty title restores the default one.

    Returns:
        Response: {"task_id", "title"} (title is null for the default one); 400
            for an invalid id or title, 404 for a missing run.
    """
    svc = get_services()
    svc.runs.file(task_id)

    data = request.get_json(silent=True)
    title = data.get("title") if isinstance(data, dict) else None
    if not isinstance(title, str):
        raise ApiError("Field 'title' must be a string.")
    title = " ".join(title.split())
    if len(title) > MAX_TITLE_LENGTH:
        raise ApiError(f"Field 'title' is too long (max {MAX_TITLE_LENGTH}).")
    svc.runs.set_title(task_id, title)
    return jsonify({"task_id": task_id, "title": title or None}), 200
