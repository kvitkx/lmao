"""Edits of a saved run: another judge, more or fewer candidates, steps to do
again.

None of them uses a model. They change the file of the run and leave it
`stopped`, so `resume` does the work. A run in progress cannot be edited.
"""

from flask import Blueprint, jsonify

from core.checkpoint import RUN_AWAITING_REVIEW, RUN_COMPLETED
from core.edits import (
    GRADE_MODES,
    REGRADE_ALL,
    with_candidates,
    with_judge,
    without_candidate,
)
from core.form import judge_params_of
from core.kinds import PROVIDER_KINDS
from core.project import Project, ProjectError
from core.registry import ID_RE
from core.store import RESET_KINDS, Store, StoreError

from .clients import RunFacts, describe_run, known_providers, record_of
from .errors import ApiError
from .services import Services, get_services
from .validation import json_object

bp = Blueprint("run_edits", __name__)


def _open(svc: Services, task_id: str) -> Store:
    svc.runs.file(task_id)
    if svc.registry.is_running(task_id):
        raise ApiError("The run is in progress.", 409)
    return svc.runs.open_for_edit(task_id)


def _check_models(svc: Services, provider_id: str, models: list[str]) -> None:
    """Builds the guarded client (a destination or a cloud route nobody confirmed
    is a 409) and checks that a runtime which serves its own models has them."""
    record = record_of(svc.providers, provider_id)
    client = svc.providers.client(record.id, models=models)
    if PROVIDER_KINDS[record.kind].verify_models:
        installed = set(client.get_models())
        missing = [model for model in models if model not in installed]
        if missing:
            raise ApiError(f"Models are not installed: {', '.join(missing)}.")


def _describe(svc: Services, project: Project) -> RunFacts:
    known = known_providers(svc.providers)
    for provider in project.providers:
        if provider.id not in known:
            raise ApiError(
                f"Provider '{provider.id}' of this run is not connected any more.",
                409,
            )
    return describe_run(svc.providers, project)


def _reply(store: Store, task_id: str, **extra):
    return jsonify(
        {"task_id": task_id, "status": store.status()["status"], **extra}
    ), 200


@bp.post("/api/results/<task_id>/judge")
def change_judge(task_id: str):
    """Puts another judge on a saved run.

    Expects judge_provider and judge, optionally judge_params and `mode`:
    `regrade_all` (the default: every grade, and every reference that was not
    provided, is made again) or `grade_remaining` (the grades that were made
    stay; failed grades and references that could not be written are made
    again). The answers are kept. A destination or a cloud route nobody
    confirmed is a 409 `confirmation_required`.

    Returns:
        Response: task_id, status (`stopped`: resume does the work) and
            grade_mode; or 400, 404 or 409 with the reason.
    """
    svc = get_services()
    data = json_object()
    grade_mode = data.get("mode", REGRADE_ALL)
    if grade_mode not in GRADE_MODES:
        raise ApiError("Field 'mode' must be 'regrade_all' or 'grade_remaining'.")
    provider_id = data.get("judge_provider")
    model = data.get("judge")
    if not isinstance(provider_id, str) or not ID_RE.fullmatch(provider_id):
        raise ApiError("Field 'judge_provider' must be the id of a connected provider.")
    if not isinstance(model, str) or not model.strip():
        raise ApiError("Field 'judge' must be a model name.")
    try:
        params = judge_params_of({"judge_params": data.get("judge_params")})
    except ProjectError as e:
        raise ApiError(e.message) from e

    store = _open(svc, task_id)
    try:
        _check_models(svc, provider_id, [model.strip()])
        provider = known_providers(svc.providers)[provider_id]
        try:
            project = with_judge(store.project, provider, model, params)
        except ProjectError as e:
            raise ApiError(e.message) from e
        facts = _describe(svc, project)
        store.change_judge(
            project, grade_mode=grade_mode, mode=facts.mode, exposures=facts.exposures
        )
        return _reply(store, task_id, grade_mode=grade_mode)
    finally:
        store.close()


@bp.post("/api/results/<task_id>/candidates")
def add_candidates(task_id: str):
    """Adds candidates to a saved run, on the provider of the others and with
    their parameters. They are answered and graded on the next resume; nothing
    else is redone except the summary.

    Expects {"candidates": [model, ...]}.

    Returns:
        Response: task_id and status; or 400, 404 or 409 with the reason.
    """
    svc = get_services()
    models = json_object().get("candidates")
    if (
        not isinstance(models, list)
        or not models
        or not all(isinstance(name, str) and name.strip() for name in models)
    ):
        raise ApiError("Field 'candidates' must be a non-empty list of model names.")

    store = _open(svc, task_id)
    try:
        project = store.project
        names = [name.strip() for name in models]
        _check_models(svc, project.candidates[0].provider, names)
        try:
            added = with_candidates(project, names, store.used_candidate_ids())
        except ProjectError as e:
            raise ApiError(e.message) from e
        facts = _describe(svc, added)
        store.change_candidates(
            added,
            reason=f"added {', '.join(names)}",
            mode=facts.mode,
            exposures=facts.exposures,
        )
        return _reply(store, task_id)
    finally:
        store.close()


@bp.delete("/api/results/<task_id>/candidates/<candidate_id>")
def remove_candidate(task_id: str, candidate_id: str):
    """Removes a candidate from a saved run. Its rows stay in the file but no
    longer count; the summary is made again on the next resume. The last
    candidate cannot be removed.

    Returns:
        Response: task_id and status; or 400, 404 or 409 with the reason.
    """
    svc = get_services()
    store = _open(svc, task_id)
    try:
        try:
            left = without_candidate(store.project, candidate_id)
        except ProjectError as e:
            raise ApiError(e.message) from e
        facts = _describe(svc, left)
        store.change_candidates(
            left,
            reason=f"removed {candidate_id}",
            mode=facts.mode,
            exposures=facts.exposures,
        )
        return _reply(store, task_id)
    finally:
        store.close()


@bp.post("/api/results/<task_id>/resets")
def reset_step(task_id: str):
    """Makes a step of a saved run be done again on the next resume.

    Expects kind (`answer`, `grade` or `reference`), question_id and, except for
    a reference, candidate_id. An answer takes its grade with it, a reference
    the grades made against it.

    Returns:
        Response: task_id and status; or 400, 404 or 409 with the reason.
    """
    svc = get_services()
    data = json_object()
    kind = data.get("kind")
    question_id = data.get("question_id")
    candidate_id = data.get("candidate_id")
    if kind not in RESET_KINDS:
        raise ApiError("Field 'kind' must be 'reference', 'answer' or 'grade'.")
    if not isinstance(question_id, str):
        raise ApiError("Field 'question_id' must be a question id.")
    if candidate_id is not None and not isinstance(candidate_id, str):
        raise ApiError("Field 'candidate_id' must be a candidate id.")

    store = _open(svc, task_id)
    try:
        try:
            store.reset(kind, question_id, candidate_id, reason="requested")
        except (StoreError, ValueError) as e:
            raise ApiError(str(e)) from e
        return _reply(store, task_id)
    finally:
        store.close()


def _open_review(svc: Services, task_id: str) -> Store:
    store = _open(svc, task_id)
    if store.status()["status"] != RUN_AWAITING_REVIEW:
        store.close()
        raise ApiError("The run does not wait for a review.", 409)
    return store


def _review_reply(store: Store, task_id: str):
    """The progress of the review and the next answer to grade."""
    progress = store.review_progress()
    # Without a summary nothing is left to run.
    if not progress["pending"] and store.project.summary_judge is None:
        store.set_status(RUN_COMPLETED)
    return _reply(store, task_id, progress=progress, item=store.next_review_item())


@bp.get("/api/results/<task_id>/review")
def get_review(task_id: str):
    """The next answer of the human sample. It does not name the candidate.

    Returns:
        Response: task_id, status, progress (total, graded, skipped, pending)
        and item, null when nothing is left; or 400, 404 or 409.
    """
    store = _open_review(get_services(), task_id)
    try:
        return _review_reply(store, task_id)
    finally:
        store.close()


@bp.post("/api/results/<task_id>/review/<int:position>")
def grade_review(task_id: str, position: int):
    """Grades or skips one answer of the sample.

    Expects either score (a whole number from 0 to 100) or skip (true). Resume
    the run after the last answer to write the summary.

    Returns:
        Response: As `get_review`.
    """
    svc = get_services()
    data = json_object()
    skip = data.get("skip") is True
    score = data.get("score")
    if skip == (score is not None):
        raise ApiError("Send either 'score' or 'skip'.")
    store = _open_review(svc, task_id)
    try:
        try:
            store.add_human_grade(position, None if skip else score)
        except StoreError as e:
            raise ApiError(str(e)) from e
        return _review_reply(store, task_id)
    finally:
        store.close()


@bp.post("/api/results/<task_id>/review/skip")
def skip_review(task_id: str):
    """Skips every answer that still waits.

    Returns:
        Response: As `get_review`.
    """
    store = _open_review(get_services(), task_id)
    try:
        store.skip_reviews()
        return _review_reply(store, task_id)
    finally:
        store.close()
