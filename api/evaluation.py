"""The life of a run: start, stop, resume and the event stream."""

import json
from datetime import datetime

from flask import Blueprint, Response, current_app, jsonify, request

from core.checkpoint import RESUMABLE_RUNS, replay_events
from core.errors import LockBusy
from core.form import build_project
from core.lock import RunnerLock, lock_path
from core.project import Execution, Project, ProjectError
from core.provider import ProviderResolver

from .clients import (
    RunFacts,
    check_unchanged,
    describe_run,
    known_providers,
    resolve_clients,
)
from .errors import ApiError
from .run_store import NOT_FOUND
from .services import Services, get_services
from .tasks import FINAL_EVENTS, STARTED
from .validation import evaluation_payload, sanitize_tag

bp = Blueprint("evaluation", __name__)


def run_task(
    svc: Services,
    task_id: str,
    project: Project | None,
    providers: ProviderResolver,
    facts: RunFacts,
) -> None:
    """Runs the pipeline in a worker thread and reports a crash to the stream.

    Without this, an exception would end the thread silently and the SSE stream
    would wait forever for a final event. A `project` of None resumes the saved
    run of that id.
    """
    task = svc.registry.get(task_id)
    cancel = task.cancel if task is not None else None
    try:
        with RunnerLock(lock_path(svc.pipeline.data_dir)):
            if project is None:
                svc.pipeline.resume_evaluation(
                    task_id,
                    svc.registry.publish,
                    providers,
                    cancel=cancel,
                    notes=facts.notes,
                    queues=facts.queues,
                )
            else:
                svc.pipeline.run_evaluation(
                    task_id,
                    project,
                    svc.registry.publish,
                    providers,
                    cancel=cancel,
                    mode=facts.mode,
                    exposures=facts.exposures,
                    notes=facts.notes,
                    queues=facts.queues,
                )
    except LockBusy as e:
        svc.registry.publish(
            task_id,
            {"type": "error", "message": f"Runner busy: {e}."},
        )
    except Exception as e:
        # Only the class of the failure reaches the stream; the traceback is in
        # the server log.
        svc.registry.publish(
            task_id,
            {"type": "error", "message": f"Evaluation failed: {type(e).__name__}."},
        )


@bp.post("/api/evaluate")
def start_evaluation():
    """Starts a new asynchronous evaluation task.

    Expects a JSON payload with judges (objects with provider, model and
    optional id and params; may be empty), reference_judge and summary_judge
    (judge ids or null), an optional human (percent, mode), candidate_provider and
    candidates (model names, or objects with model and optional id, label,
    provider and params; see `build_project`), an optional base_rationale and a list of test_cases (question, optional tag,
    specific_rationale and reference). A model of a local runtime must be
    installed there. A destination or a cloud route that was not confirmed is a
    409 `confirmation_required`. The payload becomes the project file of the run.

    Returns:
        Response: A JSON response containing the generated task_id, status, the
            ids of the questions, the labels of the candidates the mode of the run (`local` or `cloud`), the lane of each judge (`exclusive`
            or `parallel`) and the size of the human sample (percent, q, a),
            or a 400 response describing what is wrong with the payload.
    """
    svc = get_services()
    data = evaluation_payload()

    if svc.registry.active_id():
        raise ApiError("A run is already in progress.", 409)

    limits = svc.settings_store.load()
    try:
        project = build_project(
            data,
            known_providers(svc.providers),
            Execution(workers=limits["workers"], timeout_s=limits["timeout_s"]),
        )
    except ProjectError as e:
        raise ApiError(e.message) from e

    providers = resolve_clients(svc.providers, project)
    facts = describe_run(svc.providers, project)

    first_tag = sanitize_tag(data["test_cases"][0].get("tag", "run"))
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    task_id = f"run_{first_tag}_{timestamp}"

    try:
        with RunnerLock(lock_path(svc.pipeline.data_dir)):
            pass
    except LockBusy as exc:
        raise ApiError(str(exc), 409) from None
    queued = svc.registry.add_if_idle(
        task_id, events=[{"type": "info", "message": "Task queued for execution."}]
    )
    if queued is None:
        raise ApiError("A run is already in progress.", 409)
    svc.spawn(run_task, svc, task_id, project, providers, facts)

    questions = [question.id for question in project.questions]
    # A judge without a queue of its own is answered in turn with the others.
    judges = [
        {
            "id": judge.id,
            "lane": "parallel"
            if facts.queues and facts.queues[judge.id].group is None
            else "exclusive",
        }
        for judge in project.judges
    ]
    human = None
    if project.human:
        q = project.human.sample_size(len(questions))
        human = {
            "percent": round(q * 100 / len(questions), 2),
            "q": q,
            "a": q * len(project.candidates),
        }
    return jsonify(
        {
            "task_id": task_id,
            "status": "started",
            "questions": questions,
            "candidates": [c.label for c in project.candidates],
            "mode": facts.mode,
            "judges": judges,
            "human": human,
        }
    ), 202


@bp.post("/api/evaluate/<task_id>/cancel")
def cancel_evaluation(task_id: str):
    """Asks a run to stop. A candidate answer in progress is cut off at once
    (it is redone on resume); a judge call in progress finishes first.

    Returns:
        Response: 202 once the flag is set, 404 for an unknown task and 409 if
            the run is not in progress. The stream ends with a `cancelled` event.
    """
    registry = get_services().registry
    task = registry.get(task_id)
    if task is None:
        raise ApiError("Task not found", 404)
    if task.status != STARTED:
        raise ApiError("The run is not in progress.", 409)

    task.cancel.set()
    registry.publish(task_id, {"type": "cancelling"})
    return jsonify({"task_id": task_id, "status": "stopping"}), 202


@bp.post("/api/evaluate/<task_id>/resume")
def resume_evaluation(task_id: str):
    """Continues a stopped or failed run from its saved results.

    Works from the archive too, so it also resumes a run that a server restart
    cut off. The stream of the task starts over with the events of the steps
    that are already done.

    Returns:
        Response: 202 with the task id; 400, 404 or 409 with the reason.
    """
    svc = get_services()
    svc.runs.file(task_id)  # 400 for anything that is not a run id
    if svc.registry.active_id():
        raise ApiError("A run is already in progress.", 409)

    info = svc.runs.summary(task_id)
    if info is None:
        raise ApiError(NOT_FOUND, 404)
    if info["status"] not in RESUMABLE_RUNS:
        raise ApiError("The run is already complete.", 409)

    store = svc.runs.open(task_id)
    if store is None:
        raise ApiError(NOT_FOUND, 404)
    try:
        project = store.project
        replayed = replay_events(store)
    finally:
        store.close()

    check_unchanged(svc.providers, project)
    providers = resolve_clients(svc.providers, project)

    facts = describe_run(svc.providers, project)
    try:
        with RunnerLock(lock_path(svc.pipeline.data_dir)):
            pass
    except LockBusy as exc:
        raise ApiError(str(exc), 409) from None
    queued = svc.registry.add_if_idle(
        task_id, events=[{"type": "info", "message": "Run resumed."}, *replayed]
    )
    if queued is None:
        raise ApiError("A run is already in progress.", 409)
    svc.spawn(run_task, svc, task_id, None, providers, facts)

    return jsonify({"task_id": task_id, "status": "started"}), 202


@bp.get("/api/stream/<task_id>")
def stream_status(task_id: str):
    """Server-Sent Events (SSE) endpoint to push real-time updates to the client.

    Args:
        task_id (str): The unique identifier of the task to monitor.

    Returns:
        Response: A continuous text/event-stream response.
    """
    registry = get_services().registry
    heartbeat = current_app.config["HEARTBEAT_SEC"]

    # A reconnecting EventSource sends the id of the last event it got:
    # continue right after it.
    last = request.headers.get("Last-Event-ID", "")
    start = int(last) + 1 if last.isdecimal() else 0

    def generate():
        task = registry.get(task_id)
        if not task:
            yield f"data: {json.dumps({'type': 'error', 'message': 'Task not found'})}\n\n"
            return

        # An id the task never had belongs to another run of the same id.
        idx = start if start <= len(task.events) else 0
        while True:
            # Sleeps until an event is published. No event within the heartbeat:
            # a comment line, which EventSource ignores, but whose write fails
            # when the client is gone and ends this generator.
            ready, event = registry.wait_for(task, idx, heartbeat)

            if not ready:
                yield ": ping\n\n"
                continue
            if event is None:
                # The tokens of a finished answer were dropped.
                idx += 1
                continue

            yield f"id: {idx}\ndata: {json.dumps(event)}\n\n"

            # Stop streaming if the task has finished or failed.
            if event.get("type") in FINAL_EVENTS:
                break
            idx += 1

    return Response(generate(), mimetype="text/event-stream")
