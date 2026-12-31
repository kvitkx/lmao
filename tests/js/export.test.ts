import assert from "node:assert/strict";
import test from "node:test";

import * as lib from "../../frontend/export.ts";

const available: lib.Available = {
    judge: { provider: "local", model: "j" },
    candidates: [
        { id: "c1", label: "a", provider: "local" },
        { id: "c2", label: "b", provider: "local" },
    ],
    removed_candidates: [
        { id: "c3", label: "z", provider: "local", model: "z" },
        { id: "c4", label: "y", provider: "local", model: "y" },
    ],
    questions: [
        { id: "q1", tag: "logic" },
        { id: "q2", tag: "" },
    ],
    references: { provided: 1, generated: 1 },
    parameters: [
        { name: "temperature", value: 0, used_by: ["judge"] },
        { name: "top_p", value: null, used_by: [] },
        { name: "seed", value: 42, used_by: ["judge", "candidates"] },
    ],
    scoring: { pass_min_score: 70 },
    results: { answers: 4, grades: 3 },
    criteria: true,
    execution: false,
};

const presets: Record<lib.PresetKey, lib.PresetSpec> = {
    run_file: {
        format: "jsonl",
        include: {
            run_meta: false,
            timings: false,
            answers: false,
            grades: false,
            summary: false,
            judge_summary: false,
        },
    },
    full: { format: "sqlite", include: {} },
    results: {
        format: "csv",
        include: {
            judge: false,
            criteria: false,
            references: false,
            scoring: false,
            execution: false,
            parameters: [],
        },
    },
    report: {
        format: "pdf",
        include: {
            criteria: false,
            references: false,
            execution: false,
            answers: false,
            parameters: [],
        },
    },
};

test("allIncluded keeps every id and the parameters the run set, and no extra model", () => {
    const all = lib.allIncluded(available);

    assert.deepEqual(all.candidates, ["c1", "c2"]);
    assert.deepEqual(all.questions, ["q1", "q2"]);
    assert.deepEqual(all.parameters, ["temperature", "seed"]);
    assert.deepEqual(all.extraModels, []);
    assert.ok(lib.setParameters(available).length === 2);
});

test("a preset changes the switches and the parameters, nothing else", () => {
    const run = lib.applyPreset(presets.run_file, available);
    const results = lib.applyPreset(presets.results, available);

    assert.deepEqual(
        [run.judge, run.run_meta, run.timings, run.answers, run.grades, run.summary, run.judge_summary],
        [true, false, false, false, false, false, false],
    );
    assert.deepEqual(run.parameters, ["temperature", "seed"]);
    assert.deepEqual([results.judge, results.scoring, results.answers], [false, false, true]);
    assert.deepEqual(results.parameters, []);
    assert.deepEqual(results.candidates, ["c1", "c2"]);
});

test("activePreset names the preset until the selection is changed by hand", () => {
    const run = lib.applyPreset(presets.run_file, available);

    assert.equal(lib.activePreset(presets, run, available), "run_file");
    assert.equal(lib.activePreset(presets, lib.allIncluded(available), available), "full");
    assert.equal(lib.activePreset(presets, { ...run, questions: ["q1"] }, available), null);
    assert.equal(lib.activePreset(presets, { ...run, extraModels: ["z"] }, available), null);
    assert.equal(lib.activePreset({}, run, available), null);
});

test("toggled adds and removes without changing its input", () => {
    const list = ["a", "b"];

    assert.deepEqual(lib.toggled(list, "c"), ["a", "b", "c"]);
    assert.deepEqual(lib.toggled(list, "a"), ["b"]);
    assert.deepEqual(list, ["a", "b"]);
});

test("rows: active candidates of the run, then removed candidates", () => {
    const include = { ...lib.allIncluded(available), candidates: ["c1"], extraModels: ["z"] };

    const rows = lib.candidateRows(available, include);

    assert.deepEqual(
        rows.map((r) => [r.value, r.id, r.tag, r.checked, r.extra]),
        [
            ["c1", "c1", "a", true, false],
            ["c2", "c2", "b", false, false],
            ["z", "c3", "z", true, true],
            ["y", "c4", "y", false, true],
        ],
    );
    assert.equal(rows[3].text, "local · removed from this run");
    assert.equal(lib.groupCount(rows), "2 of 4");
});

test("rows of questions and parameters", () => {
    const include = { ...lib.allIncluded(available), questions: ["q2"] };

    const questions = lib.questionRows(available, include, (id) => `text of ${id}`);
    const parameters = lib.parameterRows(available, include);

    assert.deepEqual(
        questions.map((r) => [r.id, r.tag, r.text, r.checked]),
        [
            ["q1", "logic", "text of q1", false],
            ["q2", "", "text of q2", true],
        ],
    );
    assert.deepEqual(
        parameters.map((r) => [r.id, r.tag, r.text, r.checked]),
        [
            ["temperature", "0", "judge", true],
            ["top_p", "model default", "not set in this run", false],
            ["seed", "42", "judge · candidates", true],
        ],
    );
});

test("sqlite carries no selection, so it cannot carry an id the run no longer has", () => {
    const stale = { ...lib.allIncluded(available), questions: ["q1", "gone"], candidates: ["c9"] };

    assert.deepEqual(lib.requestBody("sqlite", stale, available, []), { format: "sqlite" });
    assert.deepEqual(lib.requestBody("jsonl", null, null, []), { format: "jsonl" });
});

test("a request keeps only ids and models that exist", () => {
    const include = {
        ...lib.allIncluded(available),
        answers: false,
        questions: ["q1", "gone"],
        candidates: ["c9", "c2"],
        parameters: ["seed", "top_z"],
        extraModels: ["z", "old"],
    };

    const body = lib.requestBody("csv", include, available, ["z"]);

    assert.equal(body.format, "csv");
    assert.deepEqual(body.include?.questions, ["q1"]);
    assert.deepEqual(body.include?.candidates, ["c2"]);
    assert.deepEqual(body.include?.parameters, ["seed"]);
    assert.deepEqual(body.include?.extra_models, ["z"]);
    assert.equal(body.include?.answers, false);
    assert.equal(body.include?.judge, true);
});

test("fmtBytes", () => {
    assert.deepEqual(
        [812, 3000, 1_400_000].map(lib.fmtBytes),
        ["812 B", "~3 KB", "~1.3 MB"],
    );
});

const preview = (fields: Partial<lib.Preview> = {}): lib.Preview => ({
    format: "jsonl",
    filename: "run.jsonl",
    bytes: 3000,
    preview: "{}",
    truncated: false,
    tables: null,
    counts: { questions: 1, candidates: 2, answers: 0, grades: 0 },
    check: { runnable: true, importable: true, reason: null },
    omitted: [],
    notes: [],
    available,
    presets,
    ...fields,
});

test("summaryLine counts what is in the file and says how big it is", () => {
    assert.equal(lib.summaryLine(preview()), "1 question · 2 candidates · ~3 KB");
    assert.equal(
        lib.summaryLine(preview({ counts: { questions: 5, candidates: 1, answers: 5 } })),
        "5 questions · 1 candidate · 5 answers · ~3 KB",
    );
});

test("EXTENSIONS uses md for markdown exports", () => {
    assert.equal(lib.EXTENSIONS.markdown, "md");
    assert.equal(lib.EXTENSIONS.jsonl, "jsonl");
    assert.equal(lib.EXTENSIONS.pdf, "pdf");
});

test("summaryLine leaves out a size that is not known", () => {
    assert.equal(lib.summaryLine(preview({ bytes: null })), "1 question · 2 candidates");
});

test("verdictOf: runnable and complete, runnable with parts left out, too large, not runnable, none", () => {
    assert.deepEqual(lib.verdictOf(preview()), {
        text: "runnable",
        ok: true,
        detail: "a complete run description",
    });
    assert.equal(
        lib.verdictOf(preview({ omitted: ["references", "scoring"] }))?.detail,
        "left out of the setup: references · scoring",
    );
    const large = lib.verdictOf(
        preview({ check: { runnable: true, importable: false, reason: "the file is too large for the setup import." } }),
    );
    assert.equal(large?.ok, false);
    assert.ok(large?.detail.endsWith("too large for the setup import."));
    assert.deepEqual(
        lib.verdictOf(preview({ check: { runnable: false, importable: true, reason: "the file has no judge record." } })),
        { text: "partial config", ok: true, detail: "imports into setup · the file has no judge record." },
    );
    assert.deepEqual(
        lib.verdictOf(preview({ check: { runnable: false, importable: false, reason: "the file is empty." } })),
        { text: "not importable", ok: false, detail: "the file is empty." },
    );
    assert.equal(lib.verdictOf(preview({ check: null })), null);
});

test("pdf is an enabled export format with hints and selection support", () => {
    assert.ok(lib.FORMATS.includes("pdf"));
    assert.ok(lib.FORMAT_HINTS.pdf.length > 0);
    assert.ok(lib.PREVIEW_HINTS.pdf.length > 0);

    const body = lib.requestBody("pdf", lib.allIncluded(available), available, []);
    assert.equal(body.format, "pdf");
    assert.deepEqual(body.include?.candidates, ["c1", "c2"]);
    assert.deepEqual(body.include?.questions, ["q1", "q2"]);
});

test("report preset selects pdf report sections without raw answers", () => {
    const report = lib.applyPreset(presets.report, available);

    assert.equal(lib.activePreset(presets, report, available), "report");
    assert.deepEqual(
        [report.judge, report.scoring, report.run_meta, report.timings, report.grades, report.summary, report.judge_summary],
        [true, true, true, true, true, true, true],
    );
    assert.deepEqual([report.criteria, report.references, report.execution, report.answers], [false, false, false, false]);
    assert.deepEqual(report.parameters, []);
});

test("withTheme: only a PDF carries a theme", () => {
    assert.deepEqual(lib.withTheme({ format: "pdf" }, "dark"), { format: "pdf", theme: "dark" });
    assert.deepEqual(lib.withTheme({ format: "csv" }, "dark"), { format: "csv" });
});
