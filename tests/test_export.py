"""
Unit tests for the export of a saved run.
"""

import csv
import io
import json
import re
import sqlite3

import pytest

from core.edits import without_candidate
from core.errors import ExportError
from core.export import (
    PRESETS,
    _csv_cell,
    _fence,
    build_export,
    preview_export,
)
from core.project import parse_project, resolved_params
from core.records import Selection, parse_selection
from core.snapshot import build_snapshot
from core.store import CallRecord, Store

RUN = "run_x_20260101_000000"
FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _answer(store, question, candidate, status="ok", text="4", error=None):
    return store.add_answer(
        question,
        candidate,
        status=status,
        text=text,
        done_reason="stop",
        error=error,
        truncated=False,
        call_id=None,
        input_sha256="x",
    )


def _grade(store, answer_id, score=95, error=None, comment="fine"):
    store.add_grade(
        answer_id,
        "judge",
        status="judge_error" if error else "ok",
        category=None if error else "perfect",
        score=None if error else score,
        comment="" if error else comment,
        error=error,
        call_id=None,
    )


@pytest.fixture
def store(make_run):
    """Two questions and two candidates: every kind of result once."""
    store = make_run(RUN, judge="j", models=("a", "b"), questions=2, tag="=1+1")
    store.add_reference("q1", "Four.", "generated")
    store.add_reference("q2", None, "none")
    _grade(store, _answer(store, "q1", "c1", text="```\n=x\n```"), comment="+note")
    _answer(store, "q1", "c2", "generation_error", "", "oom")
    _grade(store, _answer(store, "q2", "c1"), error="bad json")
    _grade(store, _answer(store, "q2", "c2"), score=92)
    store.add_analysis(
        {
            "models": [{"model": "a"}, {"model": "b"}],
            "recommendation": {"model": "a", "rule": "r", "confidence": "low"},
            "text": "## Verdict\n```\nnever closed",
        }
    )
    store.set_status("completed")
    return store


def _text(store, fmt, **include):
    return build_export(store, fmt, Selection(**include)).content.decode("utf-8")


def _records(store, **include):
    return [json.loads(line) for line in _text(store, "jsonl", **include).splitlines()]


def _of(records, kind):
    return [r for r in records if r["type"] == kind]


def _rows(text):
    return list(csv.DictReader(io.StringIO(text)))


RECIPE_ONLY = parse_selection(PRESETS["run_file"]["include"])


# --- JSONL ------------------------------------------------------------------


def test_the_recipe_reads_back_as_the_run(store):
    content = build_export(store, "jsonl", RECIPE_ONLY).content.decode()

    project = parse_project(content)

    assert [c.model for c in project.candidates] == ["a", "b"]
    assert [q.reference for q in project.questions] == ["Four.", None]
    assert project.judges[0] == store.project.judges[0]
    assert project.providers[0].base_url is None  # the address of a local runtime
    assert project.scoring == store.project.scoring


def test_results_are_skipped_when_the_file_is_read(store):
    full = _text(store, "jsonl")
    recipe = build_export(store, "jsonl", RECIPE_ONLY).content.decode()

    assert parse_project(full) == parse_project(recipe)
    assert [r["type"] for r in _records(store)].count("answer") == 4


def test_answers_and_grades_are_separate_records(store):
    records = _records(store)

    answers = {(r["question"], r["candidate"]): r for r in _of(records, "answer")}
    grades = {(r["question"], r["candidate"]): r for r in _of(records, "grade")}
    assert (answers["q2", "c1"]["status"], answers["q2", "c1"]["error"]) == ("ok", None)
    assert grades["q2", "c1"]["status"] == "judge_error"
    assert grades["q2", "c1"]["error"] == "bad json"
    assert "score" not in answers["q1", "c1"]
    assert ("q1", "c2") not in grades  # nothing to grade after a failed answer
    assert answers["q1", "c2"]["error"] == "oom"


def test_a_selection_filters_the_recipe_and_the_results(store):
    records = _records(store, candidates=("c2",), questions=("q2",))

    assert [r["id"] for r in _of(records, "candidate")] == ["c2"]
    assert [r["id"] for r in _of(records, "question")] == ["q2"]
    assert [(r["question"], r["candidate"]) for r in _of(records, "answer")] == [
        ("q2", "c2")
    ]


def test_the_summary_of_a_part_is_counted_again_without_the_judge_text(store):
    [whole] = _of(_records(store), "summary")
    [part] = _of(_records(store, candidates=("c2",)), "summary")

    assert (whole["partial"], whole["text"][:10]) == (False, "## Verdict")
    assert (part["partial"], part["text"]) == (True, "")
    assert [m["model"] for m in part["models"]] == ["b"]
    assert part["recommendation"]["model"] == "b"


def test_only_the_selected_parameters_are_written(store):
    records = _records(store, parameters=("seed",))

    [judge] = _of(records, "judge")
    assert set(judge["params"]) == {"seed"}
    assert all("params" not in c for c in _of(records, "candidate"))
    assert resolved_params(store.project, store.project.judges[0])["think"] is False


def test_an_extra_model_joins_the_recipe_only(store):
    records = _records(store, candidates=(), extra_models=("z",))

    assert [(r["id"], r["model"]) for r in _of(records, "candidate")] == [("c3", "z")]
    assert _of(records, "answer") == []


def test_available_lists_removed_candidates_from_run_history(make_run):
    store = make_run(RUN, judge="j", models=("a", "b"), questions=1)
    call_id = store.add_call("answer", CallRecord(provider_id="local", model="b"))
    store.add_answer(
        "q1",
        "c2",
        status="ok",
        text="hello",
        done_reason="stop",
        error=None,
        truncated=False,
        call_id=call_id,
        input_sha256="x",
    )
    store.change_candidates(without_candidate(store.project, "c2"), reason="removed")

    removed = preview_export(store, "jsonl", Selection())["available"][
        "removed_candidates"
    ]

    assert removed == [{"id": "c2", "label": "b", "provider": "local", "model": "b"}]


# --- CSV --------------------------------------------------------------------


def test_csv_has_one_row_per_answer(store):
    rows = _rows(_text(store, "csv"))

    assert [(r["question"], r["model"]) for r in rows] == [
        ("q1", "a"),
        ("q1", "b"),
        ("q2", "a"),
        ("q2", "b"),
    ]
    assert [r["status"] for r in rows] == [
        "ok",
        "generation_error",
        "judge_error",
        "ok",
    ]
    assert (rows[0]["score"], rows[1]["error"], rows[2]["error"]) == (
        "95",
        "oom",
        "bad json",
    )


def test_csv_columns_follow_the_selection(store):
    header = _text(
        store, "csv", answers=False, timings=False, references=False
    ).splitlines()[0]

    assert (
        header
        == "question,tag,model,score,category,disagreement,status,judge_model,judge_score,judge_comment,error"
    )


def test_csv_without_results_lists_the_summary_or_the_recipe(store):
    summary = _rows(_text(store, "csv", answers=False, timings=False, grades=False))
    recipe = _rows(
        _text(store, "csv", answers=False, timings=False, grades=False, summary=False)
    )

    assert [r["model"] for r in summary] == ["a", "b"]
    assert {"judge", "candidate", "question"} <= {r["section"] for r in recipe}


def test_csv_defuses_formulas(store):
    for row in csv.reader(io.StringIO(_text(store, "csv"))):
        for cell in row:
            assert not cell.startswith(FORMULA_PREFIXES)


@pytest.mark.parametrize("value", ["=SUM(1+1)", "+1", "-1", "@a", "\tx", "\rx"])
def test_csv_cell_prefixes_formula_starters(value):
    assert _csv_cell(value) == "'" + value


def test_csv_cell_keeps_ordinary_values():
    assert (_csv_cell("logic"), _csv_cell(-1.5), _csv_cell(None)) == ("logic", -1.5, "")


# --- Markdown ---------------------------------------------------------------


@pytest.mark.parametrize(
    "text, expected",
    [
        ("plain", "```\nplain\n```"),
        ("a ``` b", "````\na ``` b\n````"),
        ("`````", "``````\n`````\n``````"),
    ],
)
def test_fence_is_longer_than_any_backtick_run_inside(text, expected):
    assert _fence(text) == expected


def test_markdown_has_the_sections_in_order(store):
    markdown = _text(store, "markdown")
    parts = [
        f"# {RUN}",
        "judge: j · mode: local",
        "## Setup",
        "## Summary",
        "## Models",
        "## Questions",
        "### q1 · =1+1",
        "#### a",
        "#### b",
        "### q2",
    ]

    positions = [markdown.index(part) for part in parts]

    assert positions == sorted(positions)


def test_markdown_fences_answers_and_quotes_the_judge_text(store):
    markdown = _text(store, "markdown")

    assert "````\n```\n=x\n```\n````" in markdown
    assert "> ## Verdict\n> ```\n> never closed" in markdown


def test_markdown_leaves_out_what_was_not_selected(store):
    markdown = _text(
        store,
        "markdown",
        judge=False,
        references=False,
        summary=False,
        judge_summary=False,
    )

    assert "judge: j" not in markdown
    assert "Reference answer" not in markdown
    assert "## Summary" not in markdown


# --- SQLite -----------------------------------------------------------------


def test_sqlite_is_the_whole_run_as_one_file(store, tmp_path):
    path = tmp_path / "copy.sqlite"
    path.write_bytes(build_export(store, "sqlite", Selection(judge=False)).content)

    copy = Store.open(str(path), readonly=True)
    try:
        assert build_snapshot(copy) == build_snapshot(store)
    finally:
        copy.close()
    database = sqlite3.connect(path)
    assert database.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    database.close()


# --- the preview ------------------------------------------------------------


def _preview(store, fmt="jsonl", **include):
    return preview_export(store, fmt, Selection(**include))


def test_a_complete_recipe_is_runnable_and_leaves_nothing_out(store):
    preview = _preview(store)

    assert preview["check"] == {"runnable": True, "importable": True, "reason": None}
    assert preview["omitted"] == []
    assert preview["counts"] == {
        "questions": 2,
        "candidates": 2,
        "answers": 4,
        "grades": 3,
    }
    available = preview["available"]
    assert available["references"] == {"provided": 0, "generated": 1}
    assert available["results"] == {"answers": 4, "grades": 3}
    assert available["scoring"]["pass_min_score"] == 70
    assert [p["name"] for p in available["parameters"]] == [
        "max_output_tokens",
        "context_length",
        "temperature",
        "top_p",
        "top_k",
        "seed",
        "think",
    ]
    seed = next(p for p in available["parameters"] if p["name"] == "seed")
    assert (seed["value"], seed["used_by"]) == (42, ["judge"])
    top_p = next(p for p in available["parameters"] if p["name"] == "top_p")
    assert (top_p["value"], top_p["used_by"]) == (None, [])


@pytest.mark.parametrize(
    "include, reason",
    [
        ({"candidates": ()}, "the file has no candidate record."),
        ({"questions": ()}, "the file has no question record."),
    ],
)
def test_a_recipe_without_a_required_part_is_not_runnable_but_importable(
    store, include, reason
):
    preview = _preview(store, **include)

    assert preview["check"]["runnable"] is False
    assert preview["check"]["importable"] is True
    assert preview["check"]["reason"] == reason


def test_a_recipe_without_judges_is_a_speed_run(store):
    assert _preview(store, judge=False)["check"]["runnable"] is True


def test_a_file_too_large_to_import_is_still_runnable(store, monkeypatch):
    monkeypatch.setattr("core.export.MAX_PROJECT_BYTES", 10)

    check = _preview(store)["check"]

    assert (check["runnable"], check["importable"]) == (True, False)


def test_the_preview_names_what_the_recipe_lost(store):
    preview = _preview(store, references=False, parameters=(), questions=("q1",))

    assert preview["omitted"] == ["questions", "references", "parameters"]


def test_the_preview_is_cut(store, monkeypatch):
    monkeypatch.setattr("core.export.PREVIEW_LINES", 2)

    preview = _preview(store)

    assert preview["truncated"] is True
    assert preview["preview"].count("\n") == 1


def test_only_parameters_exports_a_standalone_params_record(store):
    records = _records(
        store,
        judge=False,
        criteria=False,
        references=False,
        scoring=False,
        execution=False,
        run_meta=False,
        timings=False,
        answers=False,
        grades=False,
        summary=False,
        judge_summary=False,
        candidates=(),
        questions=(),
        parameters=("seed",),
    )

    [params] = _of(records, "params")
    assert params["seed"] == 42


def test_empty_scope_adds_a_note_for_results(store):
    preview = _preview(store, "csv", candidates=(), questions=(), answers=True)

    assert (
        "no candidates or questions selected in scope: results are empty."
        in preview["notes"]
    )


def test_timings_and_judge_summary_are_independent(store):
    records = _records(
        store,
        run_meta=False,
        answers=False,
        timings=True,
        grades=False,
        summary=False,
        judge_summary=True,
    )

    assert _of(records, "run") == []
    assert "answer" not in _of(records, "answer")[0]
    assert "tps" in _of(records, "answer")[0]
    [summary] = _of(records, "summary")
    assert "models" not in summary
    assert summary["text"].startswith("## Verdict")


def test_the_preview_of_sqlite_counts_rows_and_says_it_is_not_filtered(store):
    preview = _preview(store, "sqlite", judge=False)

    assert preview["preview"] is None and preview["check"] is None
    assert preview["tables"]["answers"] == 4
    assert "the selection does not apply to sqlite." in preview["notes"]


# --- selections and secrets -------------------------------------------------


@pytest.mark.parametrize(
    "include",
    [
        {"nope": True},
        {"judge": "yes"},
        {"questions": "q1"},
        {"candidates": [1]},
    ],
)
def test_a_malformed_selection_is_refused(include):
    with pytest.raises(ExportError):
        parse_selection(include)


@pytest.mark.parametrize(
    "selection",
    [
        Selection(parameters=("top_z",)),
        Selection(candidates=("c9",)),
        Selection(extra_models=("a",)),
    ],
)
def test_a_selection_the_run_cannot_answer_is_refused(store, selection):
    with pytest.raises(ExportError):
        build_export(store, "jsonl", selection)


@pytest.mark.parametrize("fmt", ["json", "jsonl", "csv", "markdown", "sqlite", "pdf"])
def test_no_export_holds_a_key(make_run, services, remote, fmt):
    store = make_run(RUN, judge_provider="remote", status="completed")

    content = build_export(store, fmt, Selection()).content

    assert b"sk-secret" not in content


def test_the_json_report_says_when_the_run_started(store):
    report = json.loads(_text(store, "json"))

    assert report["run"]["started_at"] == store.status()["created_at"]


# --- PDF --------------------------------------------------------------------


def test_pdf_preview_does_not_render_and_still_checks_ids(store, monkeypatch):
    def fail(*args, **kwargs):
        raise AssertionError("the preview rendered the PDF")

    monkeypatch.setattr("core.pdf.render_pdf", fail)

    assert preview_export(store, "pdf", Selection())["bytes"] is None
    for selection in (
        Selection(candidates=("c9",)),
        Selection(questions=("q9",)),
        Selection(parameters=("top_z",)),
    ):
        with pytest.raises(ExportError):
            preview_export(store, "pdf", selection)


@pytest.mark.parametrize(
    ("text", "fallbacks"),
    [
        ("", 0),
        ("a\n\nb", 0),
        ("a\n\n", 0),
        ("wrapped words " * 40, 0),
        ("x" * 500, 0),
        (" " + "x" * 300, 0),
        ("Привіт, світе: ґ є ї ё " * 20, 0),
        ("\tindented", 0),
        ("\t", 0),
        ("漢字テキスト " * 40, 1),
        ("done 🎉\nplain\n👍", 2),
    ],
)
def test_a_code_box_fills_every_line_it_takes(monkeypatch, text, fallbacks):
    from core.pdf import LIGHT, _draw_code_box, _ReportPDF

    pdf = _ReportPDF("t", LIGHT)
    pdf.add_page()
    calls = []
    multi_cell = pdf.multi_cell

    def spy(*args, **kwargs):
        calls.append(args)
        return multi_cell(*args, **kwargs)

    monkeypatch.setattr(pdf, "multi_cell", spy)
    top, start = pdf.get_y(), len(pdf.pages[1].contents)

    _draw_code_box(pdf, text)

    drawn = bytes(pdf.pages[1].contents[start:])
    heights = [float(h) for h in re.findall(rb"([\d.]+) re f", drawn)]
    assert heights
    assert sum(heights) == pytest.approx((pdf.get_y() - top) * pdf.k, abs=0.1)
    # Both ways of drawing start the text at the same inset.
    insets = {float(x) / pdf.k for x in re.findall(rb"BT ([\d.]+) ", drawn)}
    assert all(x == pytest.approx(15.5, abs=0.01) for x in insets)
    assert len(calls) == fallbacks


@pytest.mark.parametrize(
    "line",
    [
        "a" * 125 + " b",
        "a" * 10 + " " + "a" * 140,
        "a" * 124 + "     b",
        " " * 130 + "a",
        " " + "a" * 300,
    ],
)
def test_the_fast_wrap_breaks_lines_as_multi_cell_does(line):
    from core.pdf import LIGHT, _ReportPDF, _wrap_mono

    pdf = _ReportPDF("t", LIGHT)
    pdf.add_page()
    pdf.set_font("Mono", "", 6.8)
    columns = 125
    # A cell this wide holds `columns` characters between its two margins.
    width = (columns + 0.5) * pdf.get_string_width(" ") + 2 * pdf.c_margin

    expected = pdf.multi_cell(width, 3.4, line, dry_run=True, output="LINES")

    ours = [part.rstrip() for part in _wrap_mono(line, columns)]
    assert ours == [part.rstrip() for part in expected]


def _pdf_texts(monkeypatch, record, selection):
    """The texts of the cells of a PDF that holds one summary record."""
    from core.pdf import _ReportPDF, render_pdf

    texts = []
    cell = _ReportPDF.cell

    def spy(self, w=None, h=None, text="", *args, **kwargs):
        texts.append(text)
        return cell(self, w, h, text, *args, **kwargs)

    monkeypatch.setattr(_ReportPDF, "cell", spy)
    render_pdf([record], selection, "t")
    return texts


@pytest.mark.parametrize("text", ["The judge says so.", ""])
def test_a_judge_text_only_pdf_has_no_verdict(monkeypatch, text):
    from core.pdf import pdf_manifest

    record = {"type": "summary", "partial": False, "text": text}
    selection = Selection(summary=False)

    texts = _pdf_texts(monkeypatch, record, selection)
    manifest = pdf_manifest([record], selection, "t")

    assert "no recommendation" not in texts
    assert "mean score" not in texts
    assert ("01 summary" in texts) == bool(text)
    assert ("01 summary (judge text)" in manifest) == bool(text)


def test_a_pdf_keeps_literal_nb_and_expands_tabs(monkeypatch):
    from core.pdf import LIGHT, _draw_code_box, _ReportPDF

    pdf = _ReportPDF("t", LIGHT)
    pdf.add_page()
    texts = []
    cell = pdf.cell

    def spy(w=None, h=None, text="", *args, **kwargs):
        texts.append(text)
        return cell(w, h, text, *args, **kwargs)

    monkeypatch.setattr(pdf, "cell", spy)
    _draw_code_box(pdf, "\tvalue = '{nb}'")

    assert "    value = '{nb}'" in texts
    assert pdf.str_alias_nb_pages != "{nb}"


def test_pdf_manifest_omits_empty_sections():
    from core.pdf import pdf_manifest

    summary = {"type": "summary", "partial": False, "models": [], "recommendation": {}}
    manifest = pdf_manifest([summary], Selection(), "t")
    assert "01 summary" in manifest
    assert "02 models" not in manifest
    assert "03 speed vs quality" not in manifest
    assert "05 hardest questions" not in manifest


def test_a_pdf_summary_without_a_recommended_model_says_so(monkeypatch):
    record = {
        "type": "summary",
        "partial": False,
        "models": [],
        "recommendation": {"model": None},
    }

    assert "no recommendation" in _pdf_texts(monkeypatch, record, Selection())


def test_pdf_export_is_valid_binary_and_preview_is_manifest(store):
    export = build_export(store, "pdf", Selection())
    preview = preview_export(store, "pdf", Selection())

    assert export.content.startswith(b"%PDF-")
    assert len(export.content) > 1000
    assert preview["format"] == "pdf"
    assert preview["truncated"] is False
    assert preview["tables"] is None
    assert preview["check"] is None
    assert "01 summary" in preview["preview"]
    assert "02 models" in preview["preview"]
    assert "03 speed vs quality" not in preview["preview"]
    assert "04 details" in preview["preview"]
    assert "05 hardest questions" in preview["preview"]
    assert "06 run" in preview["preview"]
    assert "questions & answers" in preview["preview"]


def test_pdf_supports_utf8_cyrillic_and_partial_selections(make_run):
    run = make_run(RUN, judge="j", models=("m1", "m2"), questions=1, tag="кирилиця")
    run.add_reference("q1", "Еталонна відповідь українською.", "provided")
    ans = run.add_answer(
        "q1",
        "c1",
        status="ok",
        text="Привіт, світе!\n```python\nprint('тест')\n```\n" + "рядок " * 400,
        done_reason="stop",
        error=None,
        truncated=False,
        call_id=None,
        input_sha256="x",
    )
    run.add_grade(
        ans,
        "judge",
        status="ok",
        category="perfect",
        score=95,
        comment="Чудова відповідь із кодом.",
        error=None,
        call_id=None,
    )
    run.add_analysis(
        {
            "models": [
                {
                    "model": "m1",
                    "n": 1,
                    "mean": 95.0,
                    "median": 95.0,
                    "pass_rate": 1.0,
                    "median_cps": 150.0,
                    "median_tps": 50.0,
                    "median_time_sec": 0.6,
                    "avg_chars": 200,
                    "score_per_gb": 40.0,
                    "tokens_per_pass": 100,
                    "size_bytes": 2_200_000_000,
                    "memory_bytes": 2_500_000_000,
                    "vram_bytes": 2_000_000_000,
                },
                {
                    "model": "m2",
                    "n": 1,
                    "mean": 72.0,
                    "median": 72.0,
                    "pass_rate": 1.0,
                    "median_cps": 220.0,
                    "median_tps": 70.0,
                    "median_time_sec": 0.3,
                    "avg_chars": 150,
                    "score_per_gb": 50.0,
                    "tokens_per_pass": 80,
                    "size_bytes": 1_500_000_000,
                    "memory_bytes": 1_600_000_000,
                    "vram_bytes": 1_600_000_000,
                },
            ],
            "recommendation": {
                "model": "m1",
                "rule": "fastest_above_threshold",
                "confidence": "low",
            },
            "text": "Підсумок судді українською.",
        }
    )
    run.set_status("completed")

    full_pdf = build_export(run, "pdf", Selection()).content
    assert full_pdf.startswith(b"%PDF-")
    assert full_pdf.count(b"/Type /Page") >= 3  # multi-page long answer

    summary_only = build_export(
        run,
        "pdf",
        Selection(
            judge=False,
            criteria=False,
            references=False,
            scoring=False,
            execution=False,
            run_meta=False,
            timings=False,
            answers=False,
            grades=False,
            summary=True,
            judge_summary=False,
        ),
    ).content
    assert summary_only.startswith(b"%PDF-")

    empty_pdf = build_export(
        run,
        "pdf",
        Selection(
            judge=False,
            criteria=False,
            references=False,
            scoring=False,
            execution=False,
            run_meta=False,
            timings=False,
            answers=False,
            grades=False,
            summary=False,
            judge_summary=False,
            candidates=(),
            questions=(),
            parameters=(),
        ),
    ).content
    assert empty_pdf.startswith(b"%PDF-")


def test_pdf_dark_theme_and_invalid_theme():
    from core.pdf import render_pdf

    dark = render_pdf([], Selection(), "Dark Report", theme="dark")
    assert dark.startswith(b"%PDF-")
    with pytest.raises(ValueError, match="Unknown PDF theme"):
        render_pdf([], Selection(), "Bad Theme", theme="neon")  # type: ignore[arg-type]


def test_report_preset_builds_compact_pdf_without_raw_answers(store):
    preset = PRESETS["report"]
    selection = parse_selection(preset["include"])

    export = build_export(store, preset["format"], selection)
    preview = preview_export(store, preset["format"], selection)

    assert preset["format"] == "pdf"
    assert export.content.startswith(b"%PDF-")
    assert "01 summary" in preview["preview"]
    assert "02 models" in preview["preview"]
    assert "04 details" in preview["preview"]
    assert "05 hardest questions" in preview["preview"]
    assert "06 run" in preview["preview"]
    assert "questions & answers" not in preview["preview"]


def test_json_report_keeps_only_the_selected_scope(store):
    report = json.loads(_text(store, "json", candidates=("c2",), questions=("q2",)))

    assert [m["model"] for m in report["models"]] == ["b"]
    assert report["models"][0]["summary"]["n"] == 0
    assert [i["id"] for i in report["items"]] == ["q2"]
    assert [a["model"] for a in report["items"][0]["answers"]] == ["b"]


def test_json_report_empties_excluded_parts(store):
    report = json.loads(
        _text(
            store,
            "json",
            run_meta=False,
            timings=False,
            answers=False,
            summary=False,
            references=False,
        )
    )

    assert report["run"]["status"] is None
    assert report["run"]["started_at"] is None
    assert report["models"][0]["summary"] is None
    assert report["items"][0]["reference"] is None
    answer = report["items"][0]["answers"][0]
    assert answer["text"] is None
    assert answer["latency_ms"] is None
    assert answer["judgments"]


def test_json_report_without_results_has_no_answers(store):
    report = json.loads(
        _text(store, "json", answers=False, timings=False, grades=False)
    )

    assert all(item["answers"] == [] for item in report["items"])


@pytest.fixture
def judged(tmp_path):
    """One answer that two judges and a human graded."""
    records = [
        {"type": "lmao", "format": 2},
        {"type": "provider", "id": "local", "kind": "ollama"},
        {"type": "judge", "id": "j1", "provider": "local", "model": "one"},
        {"type": "judge", "id": "j2", "provider": "local", "model": "two"},
        {"type": "judging", "summary": "j2"},
        {"type": "human", "percent": 100, "mode": "equal_judge"},
        {"type": "candidate", "id": "c1", "provider": "local", "model": "a"},
        {"type": "question", "id": "q1", "question": "Q"},
    ]
    project = parse_project("\n".join(json.dumps(r) for r in records) + "\n")
    run = Store.create(
        str(tmp_path / "judged"), project, run_id=RUN, mode="local", durable=False
    )
    run.add_reference("q1", None, "off")
    answer = _answer(run, "q1", "c1")
    for judge, score, comment in (("j1", 90, "+good"), ("j2", 60, "weak")):
        run.add_grade(
            answer,
            judge,
            status="ok",
            category="acceptable",
            score=score,
            comment=comment,
            error=None,
            call_id=None,
        )
    run.add_human_grade(run.next_review_item()["position"], 30)
    yield run
    run.close()


def test_every_grade_and_the_final_score_are_exported(judged):
    records = _records(judged)

    grades = [(g["kind"], g.get("judge"), g["score"]) for g in _of(records, "grade")]
    assert grades == [("llm", "j1", 90), ("llm", "j2", 60), ("human", None, 30)]
    [verdict] = _of(records, "verdict")
    assert (verdict["score"], verdict["disagreement"]) == (60, True)
    [row] = _rows(_text(judged, "csv"))
    assert (row["score"], row["j1_score"], row["human_score"]) == ("60", "90", "30")
    assert row["j1_comment"] == "'+good"
    markdown = _text(judged, "markdown")
    assert "disagreement" in markdown
    assert "human: score 30" in markdown
    assert build_export(judged, "pdf", Selection()).content.startswith(b"%PDF")


def test_leaving_out_a_judge_keeps_the_final_score(judged):
    records = _records(judged, judges=("j1",))

    assert [g.get("judge") for g in _of(records, "grade")] == ["j1", None]
    assert _of(records, "verdict")[0]["score"] == 60
    assert [j["id"] for j in _of(records, "judge")] == ["j1"]
    assert _of(records, "judging") == []
    report = json.loads(_text(judged, "json", judges=("j1",)))
    answer = report["items"][0]["answers"][0]
    assert answer["score"] == 60
    assert [j["kind"] for j in answer["judgments"]] == ["llm", "human"]


def test_an_unknown_judge_cannot_be_selected(judged):
    with pytest.raises(ExportError, match="unknown judge 'x'"):
        _text(judged, "jsonl", judges=("x",))
