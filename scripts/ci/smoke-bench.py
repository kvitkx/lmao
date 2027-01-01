#!/usr/bin/env python3
"""Times scoring and the JSON, CSV and PDF exports on a synthetic run.

No network and no model: the run is written to a temporary directory. The
timings are informational, so a slow run never fails.

The first PDF export is cold: it includes the import of `fpdf2`. This is true
only in a new process, and only while no earlier step imports `core.pdf`.
"""

import os
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

# Run as a file, so the repository root is not on the path by itself.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from core.export import build_export, preview_export  # noqa: E402
from core.form import build_project  # noqa: E402
from core.logging import configure_logging  # noqa: E402
from core.project import Provider  # noqa: E402
from core.records import Selection  # noqa: E402
from core.scoring import recommend, summarize_questions  # noqa: E402
from core.snapshot import build_snapshot  # noqa: E402
from core.store import CallRecord, Store, run_path  # noqa: E402

MODELS = 5
QUESTIONS = 60
SOFT_LIMIT_SEC = 3.0


def _build_run(directory: str) -> Store:
    providers = {"local": Provider("local", "ollama", "http://localhost:11434")}
    project = build_project(
        {
            "judges": [{"provider": "local", "model": "judge"}],
            "reference_judge": "judge",
            "summary_judge": "judge",
            "candidate_provider": "local",
            "candidates": [f"model-{i}" for i in range(1, MODELS + 1)],
            "test_cases": [
                {"question": f"Question {i}?"} for i in range(1, QUESTIONS + 1)
            ],
        },
        providers,
    )
    store = Store.create(
        run_path(directory, "run_bench_20260101_000000"),
        project,
        run_id="run_bench_20260101_000000",
        mode="local",
        durable=False,
    )
    for q, question in enumerate(project.questions):
        store.add_reference(question.id, "Reference answer. " * 10, "provided")
        for c, candidate in enumerate(project.candidates):
            call_id = store.add_call(
                "answer",
                CallRecord(
                    "local",
                    candidate.model,
                    load_sec=0.0,
                    eval_sec=1.0 + c / 10,
                    total_sec=1.2 + c / 10,
                    prompt_tokens=50,
                    output_tokens=100 + q,
                    tokens_per_second=40.0 + c,
                ),
            )
            answer_id = store.add_answer(
                question.id,
                candidate.id,
                status="ok",
                text="A synthetic answer. " * 20,
                done_reason="stop",
                error=None,
                truncated=False,
                call_id=call_id,
                input_sha256="bench",
            )
            score = (q * 7 + c * 13) % 101
            store.add_grade(
                answer_id,
                "judge",
                status="ok",
                category="perfect",
                score=score,
                comment="Synthetic grade.",
                error=None,
                call_id=None,
            )
    store.set_status("completed")
    return store


def _timed(function: Callable[[], object]) -> tuple[float, object]:
    started = time.perf_counter()
    result = function()
    return time.perf_counter() - started, result


def run_benchmark() -> str:
    """Returns the timings as a Markdown table."""
    with tempfile.TemporaryDirectory() as directory:
        store = _build_run(directory)
        try:
            snapshot = build_snapshot(store)
            footprints = store.footprints()

            def score() -> None:
                stats = summarize_questions(
                    snapshot["questions_results"], snapshot["candidates"], footprints
                )
                recommend(stats)

            def export(name: str, fmt: str) -> tuple[str, float, str]:
                seconds, result = _timed(lambda: build_export(store, fmt, Selection()))
                return name, seconds, f"{len(result.content) / 1024:.1f} KiB"

            rows = [
                ("scoring", _timed(score)[0], "–"),
                export("export json", "json"),
                export("export csv", "csv"),
                export("export pdf (cold)", "pdf"),
            ]
            # Not in the total: the total counts each kind of work once.
            warm = export("export pdf (warm)", "pdf")
            preview = _timed(lambda: preview_export(store, "pdf", Selection()))[0]
            extra_rows = [warm, ("preview pdf", preview, "–")]
        finally:
            store.close()

    def table(entries: list[tuple[str, float, str]]) -> list[str]:
        return [
            "| Step | Time | Output |",
            "|---|---|---|",
            *(
                f"| {name} | {sec * 1000:.1f} ms | {size} |"
                for name, sec, size in entries
            ),
        ]

    total = sum(seconds for _, seconds, _ in rows)
    lines = [
        "### Smoke benchmark",
        "",
        f"{MODELS} models × {QUESTIONS} questions, synthetic data",
        "",
        *table(rows),
        f"| total | {total * 1000:.1f} ms | |",
        "",
        "Not in the total:",
        "",
        *table(extra_rows),
        "",
    ]
    if total > SOFT_LIMIT_SEC:
        lines += [f"⚠️ Slower than the soft limit of {SOFT_LIMIT_SEC:g} s.", ""]
    return "\n".join(lines)


def main() -> None:
    configure_logging()
    report = run_benchmark()
    print(report)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as file:
            file.write(report + "\n")


if __name__ == "__main__":
    main()
