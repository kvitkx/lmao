"""
Tests of the CI smoke benchmark.
"""

import runpy
from pathlib import Path

SCRIPT = Path(__file__).parent.parent / "scripts" / "ci" / "smoke-bench.py"


def test_the_benchmark_reports_every_step(tmp_path, monkeypatch, capsys):
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))

    runpy.run_path(str(SCRIPT), run_name="__main__")

    out = capsys.readouterr().out
    steps = (
        "scoring",
        "export json",
        "export csv",
        "export pdf (cold)",
        "total",
        "export pdf (warm)",
        "preview pdf",
    )
    for step in steps:
        assert f"| {step} |" in out
    assert summary.read_text(encoding="utf-8") == out
