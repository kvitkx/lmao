"""Headless runner facade shared by CLI, API, and future MCP adapters."""

import os
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from .errors import ExportError, RunError, ValidationError
from .evaluator import MODE_LOCAL, EvaluationPipeline, judge_queues, run_mode
from .events import make_event, new_run_id
from .export import (
    EXTENSIONS,
    FORMATS,
    atomic_write_bytes,
    build_export,
)
from .kinds import PROVIDER_KINDS, is_cloud_model
from .locality import NETWORK, locate
from .lock import RunnerLock, lock_path
from .project import Project, ProjectError, parse_project
from .provider import ProviderResolver
from .records import Selection
from .registry import Registry, ResolvePolicy, resolve_clients
from .store import DB_SUFFIX, Store, StoreError, run_path


@dataclass(frozen=True)
class RunResult:
    """JSON-serializable outcome of `run` or `resume`."""

    run_id: str
    status: str
    db_path: str
    artifacts: dict[str, str]


@dataclass(frozen=True)
class ValidationReport:
    """JSON-serializable outcome of `validate`."""

    status: str
    providers: int
    candidates: int
    questions: int
    requires_cloud: bool
    errors: list[dict]


def relative_or_abs(path: str) -> str:
    """Returns `path` relative to CWD when inside CWD, else absolute."""
    abs_path = os.path.abspath(path)
    cwd = os.path.abspath(os.getcwd())
    try:
        rel = os.path.relpath(abs_path, cwd)
    except ValueError:
        return abs_path
    if rel == ".." or rel.startswith(f"..{os.sep}"):
        return abs_path
    return rel


def resolve_run_ref(run_ref: str, data_dir: str) -> tuple[str, str]:
    """Resolves a run id or `.sqlite` file path to `(run_id, db_path)`."""
    has_sep = os.sep in run_ref or "/" in run_ref
    if (run_ref.endswith(DB_SUFFIX) or has_sep) and os.path.isfile(run_ref):
        base = os.path.basename(run_ref)
        run_id = base[: -len(DB_SUFFIX)] if base.endswith(DB_SUFFIX) else base
        return run_id, os.path.abspath(run_ref)
    if run_ref.endswith(DB_SUFFIX) or has_sep:
        raise ValidationError(f"Run file not found: {run_ref}")
    candidate = run_path(os.path.join(data_dir, "history"), run_ref)
    if not os.path.isfile(candidate):
        raise ValidationError(f"Run not found: {run_ref}")
    return run_ref, os.path.abspath(candidate)


def _provider_requires_cloud(project: Project) -> bool:
    used_models: dict[str, list[str]] = {p.id: [] for p in project.providers}
    for judge in project.judges:
        used_models[judge.provider].append(judge.model)
    for c in project.candidates:
        used_models[c.provider].append(c.model)
    for provider in project.providers:
        kind = PROVIDER_KINDS.get(provider.kind)
        if kind is not None and kind.names_cloud:
            if any(is_cloud_model(m) for m in used_models.get(provider.id, ())):
                return True
        if provider.base_url:
            try:
                loc = locate(provider.base_url, "user")
                if loc.exposure == NETWORK:
                    return True
            except Exception:
                return True
    return False


def _schedule_for_project(
    registry: Registry, project: Project
) -> tuple[str, dict, dict | None]:
    """The mode, the exposures and the judge queues of a run. A provider that is
    not registered makes the run local, without queues."""
    records = {r.id: r for r in registry.records()}
    exposures: dict[str, str] = {}
    for p in project.providers:
        rec = records.get(p.id)
        if rec is not None:
            exposures[p.id] = locate(rec.base_url, rec.url_source).exposure
        elif p.base_url:
            exposures[p.id] = locate(p.base_url, "user").exposure
        else:
            exposures[p.id] = "loopback"

    judges = {j.id: (records.get(j.provider), j.model) for j in project.judges}
    cand_recs = [records.get(c.provider) for c in project.candidates]
    if None in cand_recs or any(record is None for record, _ in judges.values()):
        return MODE_LOCAL, exposures, None
    queues = judge_queues(judges, cand_recs)
    return run_mode(queues), exposures, queues


def _validate_project(
    project_path: str,
    *,
    data_dir: str,
    policy: ResolvePolicy,
) -> tuple[ValidationReport, str | None, Project | None]:
    if not os.path.isfile(project_path):
        return (
            ValidationReport(
                status="invalid",
                providers=0,
                candidates=0,
                questions=0,
                requires_cloud=False,
                errors=[
                    {
                        "line": None,
                        "message": f"Project file not found: {project_path}",
                    }
                ],
            ),
            None,
            None,
        )

    with open(project_path, encoding="utf-8") as handle:
        text = handle.read()

    try:
        project = parse_project(text)
    except ProjectError as exc:
        return (
            ValidationReport(
                status="invalid",
                providers=0,
                candidates=0,
                questions=0,
                requires_cloud=False,
                errors=[{"line": exc.line, "message": exc.message}],
            ),
            None,
            None,
        )

    errors: list[dict] = []
    registry = Registry(data_dir)
    known_ids = {r.id for r in registry.records()}
    for provider in project.providers:
        if provider.id not in known_ids and not provider.base_url:
            errors.append(
                {
                    "line": None,
                    "message": (
                        f"unknown provider '{provider.id}' "
                        "(not defined with base_url or in registry)"
                    ),
                }
            )
        if provider.auth_env and not os.environ.get(provider.auth_env):
            errors.append(
                {
                    "line": None,
                    "message": f"missing environment variable: {provider.auth_env}",
                }
            )

    requires_cloud = _provider_requires_cloud(project)
    if requires_cloud and not policy.allow_cloud:
        errors.append(
            {
                "line": None,
                "message": "project requires cloud providers; pass --allow-cloud",
            }
        )

    return (
        ValidationReport(
            status="valid" if not errors else "invalid",
            providers=len(project.providers),
            candidates=len(project.candidates),
            questions=len(project.questions),
            requires_cloud=requires_cloud,
            errors=errors,
        ),
        text,
        project,
    )


def validate(
    project_path: str,
    *,
    data_dir: str,
    policy: ResolvePolicy,
) -> ValidationReport:
    """Validates a project `.jsonl` file without locking or network calls."""
    report, _text, _project = _validate_project(
        project_path, data_dir=data_dir, policy=policy
    )
    return report


def _export_from_store(
    store: Store,
    run_id: str,
    formats: Sequence[str],
    out_dir: str,
    *,
    theme: str = "light",
) -> dict[str, str]:
    artifacts: dict[str, str] = {}
    os.makedirs(out_dir, exist_ok=True)
    for fmt in formats:
        if fmt not in FORMATS:
            raise ExportError(f"Unknown format. Use {', '.join(FORMATS)}.")
        exported = build_export(store, fmt, Selection(), theme=theme)
        ext = EXTENSIONS[fmt]
        target = os.path.join(out_dir, f"{run_id}.{ext}")
        atomic_write_bytes(target, exported.content)
        artifacts[fmt] = relative_or_abs(target)
    return artifacts


def export(
    run_ref: str,
    formats: list[str],
    out_dir: str,
    *,
    data_dir: str,
    theme: str = "light",
) -> dict[str, str]:
    """Exports a saved run without taking the runner lock or calling LLMs."""
    run_id, db_path = resolve_run_ref(run_ref, data_dir)
    try:
        store = Store.open(db_path, readonly=True)
    except StoreError as exc:
        raise ExportError(str(exc)) from None
    try:
        return _export_from_store(store, run_id, formats, out_dir, theme=theme)
    finally:
        store.close()


def _legacy_to_v1(
    run_id: str,
    payload: dict,
    on_event: Callable[[dict], None],
) -> None:
    etype = payload.get("type")
    if etype == "info":
        on_event(make_event(run_id, "warning", message=payload.get("message", "")))
    elif etype == "token":
        on_event(
            make_event(
                run_id,
                "task_progress",
                model=payload.get("model"),
                question=payload.get("question"),
                tokens=payload.get("tokens", 0),
            )
        )
    elif etype == "reference_start":
        on_event(
            make_event(
                run_id,
                "cell",
                model="reference",
                question=payload.get("question"),
                state="answering",
            )
        )
    elif etype == "reference_done":
        state = (
            "gen_error"
            if payload.get("status") == "generation_error"
            else "answer_ready"
        )
        on_event(
            make_event(
                run_id,
                "cell",
                model="reference",
                question=payload.get("question"),
                state=state,
            )
        )
    elif etype == "answer_start":
        on_event(
            make_event(
                run_id,
                "cell",
                model=payload.get("model"),
                question=payload.get("question"),
                state="answering",
            )
        )
    elif etype == "answer_done":
        state = (
            "gen_error"
            if payload.get("status") == "generation_error"
            else "answer_ready"
        )
        on_event(
            make_event(
                run_id,
                "cell",
                model=payload.get("model"),
                question=payload.get("question"),
                state=state,
                tok_s=payload.get("tokens_per_second"),
            )
        )
    elif etype == "grading_start":
        on_event(
            make_event(
                run_id,
                "cell",
                model=payload.get("model"),
                question=payload.get("question"),
                state="grading",
                judge=payload.get("judge"),
            )
        )
    elif etype == "grading_done":
        state = "graded" if payload.get("success") else "judge_error"
        on_event(
            make_event(
                run_id,
                "cell",
                model=payload.get("model"),
                question=payload.get("question"),
                state=state,
                judge=payload.get("judge"),
            )
        )


def _run_started_event(run_id: str, project: Project) -> dict:
    n_q = len(project.questions)
    n_c = len(project.candidates)
    return make_event(
        run_id,
        "run_started",
        project=project.title or run_id,
        models=[c.label for c in project.candidates],
        questions=[q.id for q in project.questions],
        totals={"reference": n_q, "answers": n_q * n_c, "grading": n_q * n_c},
    )


def _finalize_status(
    run_id: str,
    db_path: str,
    on_event: Callable[[dict], None],
    *,
    formats: Sequence[str],
    out_dir: str | None,
    theme: str,
) -> RunResult:
    store = Store.open(db_path, readonly=True)
    try:
        raw_status = store.status()["status"]
        if raw_status == "completed":
            status = "completed"
        elif raw_status in ("stopped", "awaiting_review"):
            status = raw_status
        else:
            status = "failed"
        artifacts: dict[str, str] = {}
        if status == "completed" and formats and out_dir is not None:
            artifacts = _export_from_store(store, run_id, formats, out_dir, theme=theme)
    finally:
        store.close()

    terminal = {
        "completed": "run_completed",
        "stopped": "run_stopped",
        "awaiting_review": "run_awaiting_review",
        "failed": "run_failed",
    }[status]
    on_event(make_event(run_id, terminal))
    return RunResult(
        run_id=run_id,
        status=status,
        db_path=relative_or_abs(db_path),
        artifacts=artifacts,
    )


def run(
    project_path: str,
    *,
    data_dir: str,
    policy: ResolvePolicy,
    cancel: threading.Event,
    on_event: Callable[[dict], None],
    resolver: ProviderResolver | None = None,
    formats: Sequence[str] = (),
    out_dir: str | None = None,
    theme: str = "light",
    skip_review: bool = False,
) -> RunResult:
    """Validates and executes a new evaluation run under `RunnerLock`."""
    report, text, project = _validate_project(
        project_path, data_dir=data_dir, policy=policy
    )
    if report.status != "valid" or text is None or project is None:
        first = report.errors[0]
        prefix = f"line {first['line']}: " if first["line"] is not None else ""
        raise ValidationError(f"{prefix}{first['message']}")
    registry = Registry(data_dir)
    if resolver is None:
        resolver = resolve_clients(registry, project, policy=policy)
    mode, exposures, queues = _schedule_for_project(registry, project)

    run_id = new_run_id()
    pipeline = EvaluationPipeline(data_dir=data_dir)
    db_path = run_path(pipeline.history_dir, run_id)

    with RunnerLock(lock_path(data_dir)):
        on_event(_run_started_event(run_id, project))
        try:
            pipeline.run_evaluation(
                run_id,
                project,
                lambda _tid, payload: _legacy_to_v1(run_id, payload, on_event),
                resolver,
                cancel=cancel,
                text=text,
                mode=mode,
                exposures=exposures,
                queues=queues,
                skip_review=skip_review,
            )
        except Exception as exc:
            on_event(make_event(run_id, "run_failed", error=str(exc)))
            raise RunError(str(exc)) from exc

    return _finalize_status(
        run_id, db_path, on_event, formats=formats, out_dir=out_dir, theme=theme
    )


def resume(
    run_ref: str,
    *,
    data_dir: str,
    policy: ResolvePolicy,
    cancel: threading.Event,
    on_event: Callable[[dict], None],
    retry_errors: bool = False,
    resolver: ProviderResolver | None = None,
    formats: Sequence[str] = (),
    out_dir: str | None = None,
    theme: str = "light",
    skip_review: bool = False,
) -> RunResult:
    """Resumes a saved run using its stored project snapshot under `RunnerLock`."""
    run_id, db_path = resolve_run_ref(run_ref, data_dir)
    pipeline = EvaluationPipeline(data_dir=data_dir)
    pipeline.history_dir = os.path.dirname(db_path)

    with RunnerLock(lock_path(data_dir)):
        store = Store.open(db_path)
        try:
            store.mark_stopped_if_running()
            project = store.project
            if retry_errors:
                answers, grades = store.answer_and_grade_statuses()
                for (cid, qid), (status, _) in answers.items():
                    if status == "generation_error":
                        store.reset("answer", qid, cid, reason="retry_errors")
                for (cid, qid), (status, _) in grades.items():
                    if status == "judge_error":
                        store.reset("grade", qid, cid, reason="retry_errors")
        finally:
            store.close()

        registry = Registry(data_dir)
        if resolver is None:
            resolver = resolve_clients(registry, project, policy=policy)

        queues = _schedule_for_project(registry, project)[2]
        on_event(_run_started_event(run_id, project))
        try:
            pipeline.resume_evaluation(
                run_id,
                lambda _tid, payload: _legacy_to_v1(run_id, payload, on_event),
                resolver,
                cancel=cancel,
                queues=queues,
                skip_review=skip_review,
            )
        except Exception as exc:
            on_event(make_event(run_id, "run_failed", error=str(exc)))
            raise RunError(str(exc)) from exc

    return _finalize_status(
        run_id, db_path, on_event, formats=formats, out_dir=out_dir, theme=theme
    )
