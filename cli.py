"""Headless CLI runner for LMAO (Local Model Assessment Operator).

Invoke directly with `uv run --locked python cli.py ...` in scripts and CI so
exit codes (0-4) are preserved verbatim.
"""

import argparse
import json
import os
import queue
import signal
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict
from typing import NoReturn

from core import runner
from core.checkpoint import DATA_DIR
from core.errors import ExportError, LmaoError, UsageError
from core.events import make_event
from core.export import FORMATS, build_export
from core.logging import configure_logging
from core.records import Selection
from core.registry import ResolvePolicy
from core.store import Store, StoreError

EXIT_OK = 0
EXIT_RUNTIME = 1
EXIT_USAGE = 2
EXIT_CANCELLED = 3
EXIT_LOCK_BUSY = 4

TEXT_FORMATS = frozenset({"json", "jsonl", "csv", "markdown"})
HEARTBEAT_SEC = 15.0
DEFAULT_RUN_FORMATS = "json,sqlite"
DEFAULT_PROGRESS = "auto"


def _default_data_dir() -> str:
    return os.environ.get("LMAO_DATA_DIR") or DATA_DIR


def _write_stdout_json(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _error_envelope(
    code: str,
    message: str,
    *,
    run_id: str | None = None,
    status: str = "error",
    db_path: str | None = None,
    artifacts: dict[str, str] | None = None,
) -> dict:
    return {
        "run_id": run_id,
        "status": status,
        "db_path": db_path,
        "artifacts": artifacts if artifacts is not None else {},
        "error": {"code": code, "message": message},
    }


def _emit_error(code: str, message: str, exit_code: int) -> int:
    sys.stderr.write(f"error: {message}\n")
    sys.stderr.flush()
    _write_stdout_json(_error_envelope(code, message))
    return exit_code


class _JsonArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that emits a single JSON error envelope on stdout."""

    def error(self, message: str) -> NoReturn:
        raise SystemExit(_emit_error("usage", message, EXIT_USAGE))


def _parse_formats(raw: str | None, *, default: str = DEFAULT_RUN_FORMATS) -> list[str]:
    text = default if raw is None else raw
    items = [part.strip() for part in text.split(",") if part.strip()]
    if not items:
        raise UsageError("At least one format is required.")
    seen: list[str] = []
    for fmt in items:
        if fmt not in FORMATS:
            allowed = ", ".join(FORMATS)
            raise UsageError(f"Unknown format '{fmt}'. Use {allowed}.")
        if fmt not in seen:
            seen.append(fmt)
    return seen


def _resolve_progress_mode(requested: str, quiet: bool) -> str:
    if quiet or requested == "none":
        return "none"
    if requested in ("jsonl", "text", "live"):
        return requested
    from cli_render import can_live

    if can_live():
        return "live"
    if sys.stderr.isatty():
        return "text"
    return "jsonl"


class _JsonlProgress:
    def __init__(self) -> None:
        self._last_write = time.monotonic()
        self._active: dict[tuple[str, str], dict] = {}
        self._run_id: str | None = None

    def handle(self, event: dict) -> None:
        etype = event.get("type")
        self._run_id = event.get("run_id") or self._run_id
        if etype == "task_progress":
            key = (str(event.get("model") or ""), str(event.get("question") or ""))
            if key in self._active:
                self._active[key]["tokens"] = event.get("tokens", 0)
            return
        if etype == "cell":
            key = (str(event.get("model") or ""), str(event.get("question") or ""))
            state = event.get("state")
            if state in ("answering", "grading"):
                self._active[key] = {
                    "model": key[0],
                    "question": key[1],
                    "state": state,
                    "elapsed_ms": event.get("elapsed_ms", 0),
                    "tokens": event.get("tokens", 0),
                }
            else:
                self._active.pop(key, None)
        sys.stderr.write(json.dumps(event, ensure_ascii=False) + "\n")
        sys.stderr.flush()
        self._last_write = time.monotonic()

    def maybe_heartbeat(self) -> None:
        if self._run_id is None:
            return
        if time.monotonic() - self._last_write < HEARTBEAT_SEC:
            return
        event = make_event(
            self._run_id,
            "heartbeat",
            active=list(self._active.values()),
        )
        sys.stderr.write(json.dumps(event, ensure_ascii=False) + "\n")
        sys.stderr.flush()
        self._last_write = time.monotonic()

    def finish(self) -> None:
        return None


class _TextProgress:
    def __init__(self) -> None:
        self._started = time.monotonic()
        self._totals = {"reference": 0, "answers": 0, "grading": 0}
        self._done: dict[str, set[tuple[str, str]]] = {
            "reference": set(),
            "answers": set(),
            "grading": set(),
        }
        self._last_label = "starting..."
        self._line_open = False

    def _draw(self) -> None:
        elapsed = int(time.monotonic() - self._started)
        mm, ss = divmod(elapsed, 60)
        parts = []
        for phase in ("reference", "answers", "grading"):
            total = self._totals.get(phase, 0)
            if total:
                parts.append(f"{phase} {len(self._done[phase])}/{total}")
        counts = " · ".join(parts) if parts else "running"
        line = f"[{counts}] {self._last_label} · {mm:02d}:{ss:02d}"
        sys.stderr.write(f"\r{line}\x1b[K")
        sys.stderr.flush()
        self._line_open = True

    def handle(self, event: dict) -> None:
        etype = event.get("type")
        if etype == "run_started":
            totals = event.get("totals") or {}
            self._totals = {
                "reference": int(totals.get("reference", 0)),
                "answers": int(totals.get("answers", 0)),
                "grading": int(totals.get("grading", 0)),
            }
            self._draw()
        elif etype == "warning":
            if self._line_open:
                sys.stderr.write("\n")
                self._line_open = False
            sys.stderr.write(f"warning: {event.get('message', '')}\n")
            sys.stderr.flush()
        elif etype == "cancel_requested":
            if self._line_open:
                sys.stderr.write("\n")
                self._line_open = False
            sys.stderr.write("stopping... (Ctrl+C again to abort)\n")
            sys.stderr.flush()
        elif etype == "cell":
            model = str(event.get("model") or "")
            question = str(event.get("question") or "")
            state = event.get("state")
            if model == "reference":
                if state in ("answer_ready", "gen_error"):
                    self._done["reference"].add((model, question))
            elif state in ("answer_ready", "gen_error"):
                self._done["answers"].add((model, question))
            elif state in ("graded", "judge_error"):
                self._done["answers"].add((model, question))
                self._done["grading"].add((model, question))
            self._last_label = f"{model} {question}"
            self._draw()

    def maybe_heartbeat(self) -> None:
        return None

    def finish(self) -> None:
        if self._line_open:
            sys.stderr.write("\n")
            sys.stderr.flush()
            self._line_open = False


class _NullProgress:
    def handle(self, event: dict) -> None:
        return None

    def maybe_heartbeat(self) -> None:
        return None

    def finish(self) -> None:
        return None


def _make_progress(mode: str):
    if mode == "jsonl":
        return _JsonlProgress()
    if mode == "none":
        return _NullProgress()
    return _TextProgress()


def _install_cancel_handlers(
    cancel: threading.Event,
    on_first_cancel: Callable[[], None],
    restore: str | None = None,
) -> None:
    def _handler(_signum, _frame) -> None:
        if cancel.is_set():
            if restore:
                sys.stderr.write(restore)
                sys.stderr.flush()
            os._exit(EXIT_CANCELLED)
        cancel.set()
        on_first_cancel()

    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), _handler)


def _run_with_progress(
    task: Callable[[threading.Event, Callable[[dict], None]], runner.RunResult],
    progress_mode: str,
) -> int:
    cancel = threading.Event()
    events: queue.Queue[dict] = queue.Queue()
    result_box: list[runner.RunResult] = []
    error_box: list[BaseException] = []
    cancel_emitted = False

    def _on_event(event: dict) -> None:
        events.put(event)

    def _on_first_cancel() -> None:
        nonlocal cancel_emitted
        if not cancel_emitted:
            cancel_emitted = True
            events.put(make_event("", "cancel_requested"))

    from cli_render import (
        RESTORE,
        LiveScreen,
        LiveState,
        format_final_summary,
        render,
        term_size,
    )

    is_live = progress_mode == "live"
    renderer = _make_progress("none" if is_live else progress_mode)
    live_state = LiveState() if is_live else None
    _install_cancel_handlers(
        cancel,
        _on_first_cancel,
        restore=RESTORE if is_live else None,
    )

    def _worker() -> None:
        try:
            result_box.append(task(cancel, _on_event))
        except BaseException as exc:
            error_box.append(exc)

    worker = threading.Thread(target=_worker, daemon=True)
    worker.start()

    def _drain() -> None:
        while True:
            try:
                ev = events.get_nowait()
            except queue.Empty:
                break
            if live_state is not None:
                live_state.apply(ev)
            else:
                renderer.handle(ev)

    if is_live and live_state is not None:
        with LiveScreen() as screen:
            while worker.is_alive():
                worker.join(0.1)
                _drain()
                cols, rows = term_size()
                frame = render(
                    live_state,
                    cols,
                    rows,
                    ascii_mode=screen.ascii_mode,
                    color=screen.color,
                )
                screen.draw(frame, state=live_state)
            _drain()
    else:
        try:
            while worker.is_alive():
                worker.join(0.1)
                _drain()
                renderer.maybe_heartbeat()
            _drain()
        finally:
            renderer.finish()

    if error_box:
        exc = error_box[0]
        if isinstance(exc, LmaoError):
            return _emit_error(exc.code, exc.message, exc.exit_code)
        return _emit_error("runtime", str(exc), EXIT_RUNTIME)

    result = result_box[0]
    if is_live and live_state is not None:
        sys.stderr.write(format_final_summary(live_state, result.artifacts))
        sys.stderr.flush()
    _write_stdout_json({**asdict(result), "error": None})
    if result.status == "stopped":
        return EXIT_CANCELLED
    if result.status == "failed":
        return EXIT_RUNTIME
    return EXIT_OK


def _cmd_validate(args: argparse.Namespace) -> int:
    policy = ResolvePolicy(allow_cloud=args.allow_cloud)
    report = runner.validate(args.project, data_dir=args.data_dir, policy=policy)
    _write_stdout_json(asdict(report))
    if report.status != "valid":
        for err in report.errors:
            prefix = f"line {err['line']}: " if err.get("line") is not None else ""
            sys.stderr.write(f"error: {prefix}{err['message']}\n")
        sys.stderr.flush()
        return EXIT_USAGE
    return EXIT_OK


def _cmd_export(args: argparse.Namespace) -> int:
    formats = _parse_formats(args.format, default="json")
    if args.out_dir == "-":
        if len(formats) != 1 or formats[0] not in TEXT_FORMATS:
            raise UsageError(
                "--out-dir - requires exactly one text format "
                "(json, jsonl, csv, markdown)."
            )
        _run_id, db_path = runner.resolve_run_ref(args.run_ref, args.data_dir)
        try:
            store = Store.open(db_path, readonly=True)
        except StoreError as exc:
            raise ExportError(str(exc)) from None
        try:
            exported = build_export(store, formats[0], Selection(), theme=args.theme)
        finally:
            store.close()
        sys.stdout.buffer.write(exported.content)
        sys.stdout.buffer.flush()
        return EXIT_OK

    artifacts = runner.export(
        args.run_ref,
        formats,
        args.out_dir,
        data_dir=args.data_dir,
        theme=args.theme,
    )
    run_id, db_path = runner.resolve_run_ref(args.run_ref, args.data_dir)
    _write_stdout_json(
        {
            "run_id": run_id,
            "status": "completed",
            "db_path": runner.relative_or_abs(db_path),
            "artifacts": artifacts,
            "error": None,
        }
    )
    return EXIT_OK


def _cmd_run(args: argparse.Namespace) -> int:
    formats = _parse_formats(args.format)
    policy = ResolvePolicy(allow_cloud=args.allow_cloud)
    progress_mode = _resolve_progress_mode(args.progress, args.quiet)
    return _run_with_progress(
        lambda cancel, on_event: runner.run(
            args.input,
            data_dir=args.data_dir,
            policy=policy,
            cancel=cancel,
            on_event=on_event,
            formats=formats,
            out_dir=args.out_dir,
            theme=args.theme,
            skip_review=args.skip_review,
        ),
        progress_mode,
    )


def _cmd_resume(args: argparse.Namespace) -> int:
    formats = _parse_formats(args.format)
    policy = ResolvePolicy(allow_cloud=args.allow_cloud)
    progress_mode = _resolve_progress_mode(args.progress, args.quiet)
    return _run_with_progress(
        lambda cancel, on_event: runner.resume(
            args.run_ref,
            data_dir=args.data_dir,
            policy=policy,
            cancel=cancel,
            on_event=on_event,
            retry_errors=args.retry_errors,
            formats=formats,
            out_dir=args.out_dir,
            theme=args.theme,
            skip_review=args.skip_review,
        ),
        progress_mode,
    )


def _add_common_run_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--skip-review",
        action="store_true",
        help="skip the human sample instead of ending as awaiting_review",
    )
    parser.add_argument(
        "-f",
        "--format",
        default=DEFAULT_RUN_FORMATS,
        help="comma-separated formats: json,jsonl,csv,markdown,pdf,sqlite",
    )
    parser.add_argument(
        "--out-dir",
        default=".",
        help="directory for exported artifacts (default: .)",
    )
    parser.add_argument(
        "--data-dir",
        default=_default_data_dir(),
        help="data directory for history and runner.lock (env: LMAO_DATA_DIR)",
    )
    parser.add_argument(
        "--theme",
        choices=("light", "dark"),
        default="light",
        help="theme for PDF reports (default: light)",
    )
    parser.add_argument(
        "--progress",
        choices=("auto", "live", "text", "jsonl", "none"),
        default=DEFAULT_PROGRESS,
        help="stderr progress mode (default: auto)",
    )
    parser.add_argument(
        "-q",
        dest="quiet",
        action="store_true",
        help="alias for --progress none (errors are still printed)",
    )
    parser.add_argument(
        "--allow-cloud",
        action="store_true",
        help="permit cloud/remote API providers without prompting",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = _JsonArgumentParser(
        prog="cli.py",
        description="Local Model Assessment Operator — headless CLI runner.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="run a new evaluation from a project .jsonl")
    p_run.add_argument("--input", required=True, help="path to project .jsonl file")
    _add_common_run_flags(p_run)
    p_run.set_defaults(func=_cmd_run)

    p_resume = sub.add_parser("resume", help="resume a stopped or interrupted run")
    p_resume.add_argument("run_ref", help="run id or path to .sqlite file")
    _add_common_run_flags(p_resume)
    p_resume.add_argument(
        "--retry-errors",
        action="store_true",
        help="reset generation_error and judge_error cells before resuming",
    )
    p_resume.set_defaults(func=_cmd_resume)

    p_export = sub.add_parser(
        "export", help="render reports from a saved run without calling LLMs"
    )
    p_export.add_argument("run_ref", help="run id or path to .sqlite file")
    p_export.add_argument(
        "-f",
        "--format",
        default="json",
        help="comma-separated formats: json,jsonl,csv,markdown,pdf,sqlite",
    )
    p_export.add_argument(
        "--out-dir",
        default=".",
        help="output directory, or - for stdout (single text format only)",
    )
    p_export.add_argument(
        "--data-dir",
        default=_default_data_dir(),
        help="data directory for history (env: LMAO_DATA_DIR)",
    )
    p_export.add_argument(
        "--theme",
        choices=("light", "dark"),
        default="light",
        help="theme for PDF reports (default: light)",
    )
    p_export.set_defaults(func=_cmd_export)

    p_val = sub.add_parser(
        "validate", help="validate a project .jsonl file without running models"
    )
    p_val.add_argument("project", help="path to project .jsonl file")
    p_val.add_argument(
        "--data-dir",
        default=_default_data_dir(),
        help="data directory for registry lookup (env: LMAO_DATA_DIR)",
    )
    p_val.add_argument(
        "--allow-cloud",
        action="store_true",
        help="permit cloud/remote API providers",
    )
    p_val.set_defaults(func=_cmd_validate)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    try:
        # Unconfigured, structlog prints to stdout, which carries the results.
        configure_logging()
        args = parser.parse_args(list(argv) if argv is not None else None)
        return int(args.func(args))
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else EXIT_USAGE
    except LmaoError as exc:
        return _emit_error(exc.code, exc.message, exc.exit_code)
    except Exception as exc:
        return _emit_error("runtime", str(exc), EXIT_RUNTIME)


if __name__ == "__main__":
    raise SystemExit(main())
