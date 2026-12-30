"""The project file in the UI: the setup form out as a project, a project in."""

from flask import Blueprint, jsonify

from core.form import build_project, partial_form_of
from core.project import (
    MAX_PROJECT_CHARS,
    ProjectError,
    has_results,
    parse_project_partial,
    portable,
    to_text,
)

from .clients import known_providers
from .errors import ApiError
from .services import get_services
from .validation import evaluation_payload, json_object

bp = Blueprint("project_file", __name__)

FILE_NAME = "lmao-project.jsonl"


@bp.post("/api/project/export")
def export_project():
    """Turns the setup form into the text of a project file.

    Takes the payload of /api/evaluate. The address of Ollama and llama.cpp is
    left out, so the file does not depend on this machine. No key, ever.

    Returns:
        Response: {"text", "filename"}, or 400 with the reason.
    """
    svc = get_services()
    data = evaluation_payload()
    try:
        project = build_project(data, known_providers(svc.providers))
    except ProjectError as e:
        raise ApiError(e.message) from e
    return jsonify({"text": to_text(portable(project)), "filename": FILE_NAME}), 200


@bp.post("/api/project/import")
def import_project():
    """Reads the text of a project file into the setup form.

    Nothing is connected or contacted. `provider_issues` says, for the judge and
    the candidates, whether the provider of the file is `bound` to a connected
    one, in `conflict` with it (another kind or address: a key is never given to
    an address that came from a file) or `missing`.

    Returns:
        Response: The form in the shape of the /api/evaluate payload, plus
            `provider_issues` and `notes` (what the form could not take over),
            or 400 with the reason (a problem of the file names its line).
    """
    svc = get_services()
    text = json_object().get("text")
    if not isinstance(text, str) or not text.strip():
        raise ApiError("Field 'text' must be the content of a project file.")
    if len(text) > MAX_PROJECT_CHARS:
        raise ApiError("The project file is too large.")
    try:
        form = partial_form_of(
            parse_project_partial(text), known_providers(svc.providers)
        )
        if has_results(text):
            form["notes"].append("the results in the file are not imported")
    except ProjectError as e:
        raise ApiError(str(e)) from e
    return jsonify(form), 200
