"""The project file in the UI: the setup form out as a project, a project in."""

from urllib.parse import urlsplit

from flask import Blueprint, jsonify

from core.project import ProjectError, build_project, form_of, parse_project, to_text

from .errors import ApiError
from .services import Services, get_services
from .validation import evaluation_payload, json_object

bp = Blueprint("project_file", __name__)

MAX_PROJECT_CHARS = 2_000_000
FILE_NAME = "lmao-project.jsonl"


@bp.post("/api/project/export")
def export_project():
    """Turns the setup form into the text of a project file.

    Takes the payload of /api/evaluate. The local Ollama URL is left out, so the
    file does not depend on this machine; the base URL of an OpenAI judge is
    taken from the saved connection (never the key).

    Returns:
        Response: {"text", "filename"}, or 400 with the reason.
    """
    svc = get_services()
    data = evaluation_payload()
    connection = svc.connection_store.load()
    try:
        project = build_project(
            data, openai_url=connection["base_url"] if connection else None
        )
    except ProjectError as e:
        raise ApiError(e.message) from e
    return jsonify({"text": to_text(project), "filename": FILE_NAME}), 200


def _judge_notes(svc: Services, project) -> list[str]:
    provider = project.provider(project.judge.provider)
    if provider.kind != "openai_compat":
        return []
    host = urlsplit(provider.base_url or "").netloc
    connection = svc.connection_store.load()
    if connection is None:
        return [
            f"the judge is an OpenAI-compatible API at {host}: add the connection "
            "(a project file never holds the key)"
        ]
    if connection["base_url"] != provider.base_url:
        saved = urlsplit(connection["base_url"]).netloc
        return [
            f"the judge of the file is at {host}, the saved connection is at {saved}: "
            "the run uses the saved connection"
        ]
    return []


@bp.post("/api/project/import")
def import_project():
    """Reads the text of a project file into the setup form.

    Returns:
        Response: The form in the shape of the /api/evaluate payload, plus
            `notes` (what the form could not take over), or 400 with the reason
            (a problem of the file names its line).
    """
    svc = get_services()
    text = json_object().get("text")
    if not isinstance(text, str) or not text.strip():
        raise ApiError("Field 'text' must be the content of a project file.")
    if len(text) > MAX_PROJECT_CHARS:
        raise ApiError("The project file is too large.")
    try:
        project = parse_project(text)
        form = form_of(project)
    except ProjectError as e:
        raise ApiError(str(e)) from e
    form["notes"].extend(_judge_notes(svc, project))
    return jsonify(form), 200
