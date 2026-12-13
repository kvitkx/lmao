import assert from "node:assert/strict";
import test from "node:test";

import * as details from "../../frontend/details.ts";
import * as overview from "../../frontend/overview.ts";

const stats = (model: string, fields: Record<string, unknown> = {}): any => ({
    model,
    n: 5,
    mean: 50,
    median: 50,
    pass_rate: 0.5,
    fails: 0,
    critical_fails: 0,
    errors: 0,
    judge_errors: 0,
    n_no_reference: 0,
    median_tps: 10,
    median_cps: 50,
    median_time_sec: 5,
    avg_chars: 1000,
    tokens_per_pass: 500,
    score_per_gb: 10,
    size_bytes: 2e9,
    memory_bytes: 3e9,
    vram_bytes: 3e9,
    ...fields,
});

const same = (name: string) => name;

const THRESHOLDS = { pass_min_score: 70, critical_below: 40, pass_rate: 0.7, min_questions: 5 };

// Three models; the means fix the ranks a, b, c.
function three(fields: Record<string, Record<string, unknown>> = {}): any[] {
    return [
        stats("a", { mean: 90, ...fields.a }),
        stats("b", { mean: 60, ...fields.b }),
        stats("c", { mean: 50, ...fields.c }),
    ];
}

function build(models: any[], questions: any[] = []) {
    return details.buildDetails(
        models,
        same,
        overview.rankModels(models, null),
        questions,
        THRESHOLDS,
    );
}

// An answer to a question, as saved in the results.
const answer = (model: string, score: number | null, fields: Record<string, unknown> = {}): any => ({
    model_name: model,
    status: "ok",
    category: "perfect",
    score,
    ...fields,
});

const question = (id: string, results: any[], fields: Record<string, unknown> = {}): any => ({
    id,
    tag: "",
    question: id,
    no_reference: false,
    results,
    ...fields,
});

test("score per GB: bars in rank order, the best marked, the median line", () => {
    const { scoreGb } = build(
        three({ a: { score_per_gb: 10 }, b: { score_per_gb: 30 }, c: { score_per_gb: 20 } }),
    );

    assert.deepEqual(
        scoreGb.bars.map((b) => [b.model, b.text, Math.round(b.width)]),
        [
            ["a", "10.0", 33],
            ["b", "30.0 · best", 100],
            ["c", "20.0", 67],
        ],
    );
    assert.equal(scoreGb.medianText, "20.0");
    assert.equal(Math.round(scoreGb.medianLeft as number), 67);
});

test("tokens per correct answer: lower is better, a lone outlier is cut", () => {
    const { tokPass } = build(
        three({ a: { tokens_per_pass: 100 }, b: { tokens_per_pass: 5000 }, c: { tokens_per_pass: 120 } }),
    );

    assert.deepEqual(
        tokPass.bars.map((b) => [b.model, b.text, Math.round(b.width)]),
        [
            ["a", "100 · best", 79],
            ["b", "5000 · axis cut", 100],
            ["c", "120", 95],
        ],
    );
});

test("tokens per correct answer: no cut when the values are close", () => {
    const { tokPass } = build(
        three({ a: { tokens_per_pass: 100 }, b: { tokens_per_pass: 150 }, c: { tokens_per_pass: 120 } }),
    );

    assert.equal(tokPass.bars[1].width, 100);
    assert.ok(!tokPass.bars[1].text.includes("axis cut"));
});

test("a missing value is a dash with no bar", () => {
    const { scoreGb } = build(three({ b: { score_per_gb: null } }));

    assert.deepEqual(
        [scoreGb.bars[1].text, scoreGb.bars[1].width, scoreGb.bars[1].best],
        ["–", 0, false],
    );
});

test("memory: the share in VRAM and the GPU note when a model spills over", () => {
    const { memory } = build([
        stats("a", { mean: 90, memory_bytes: 8e9, vram_bytes: 5e9 }),
        stats("b", { mean: 60, memory_bytes: 4e9, vram_bytes: 4e9 }),
        stats("c", { mean: 50, memory_bytes: null, vram_bytes: null }),
    ]);

    assert.deepEqual(
        memory.map((m) => [m.model, m.text, m.width, m.gpu]),
        [
            ["a", "8.0 GB · 63% GPU", 100, 62.5],
            ["b", "4.0 GB", 50, 100],
            ["c", "–", 0, 100],
        ],
    );
});

test("tokens vs characters: round axes, a ray for the fewest and for the most characters per token", () => {
    const { scatter } = build([
        stats("a", { mean: 90, median_tps: 10, median_cps: 40 }),
        stats("b", { mean: 60, median_tps: 20, median_cps: 100 }),
        stats("c", { mean: 50, median_tps: null, median_cps: 30 }),
    ]);

    assert.deepEqual(scatter.xTicks.map((t) => t.text), ["0", "10", "20", "30"]);
    assert.deepEqual(scatter.yTicks.map((t) => t.text), ["0", "50", "100", "150"]);
    assert.deepEqual(
        scatter.points.map((p) => [p.model, Math.round(p.left), Math.round(p.bottom)]),
        [
            ["a", 33, 27],
            ["b", 67, 67],
        ],
    );
    assert.deepEqual(
        scatter.rays.map((r) => [r.label, r.x2, Math.round(r.y2), r.edge]),
        [
            ["min 4.0 chars/token", 100, 80, "right"],
            ["max 5.0 chars/token", 100, 100, "right"],
        ],
    );
    assert.deepEqual(scatter.missing, ["c"]);
});

test("tokens vs characters: a steep ray ends on the top edge", () => {
    const { scatter } = build([
        stats("a", { mean: 90, median_tps: 1, median_cps: 100 }),
        stats("b", { mean: 60, median_tps: 100, median_cps: 50 }),
    ]);

    const [lowest, highest] = scatter.rays;

    assert.deepEqual(
        [lowest.label, lowest.edge, lowest.x2, lowest.y2, lowest.title],
        ["min 0.5 chars/token", "right", 100, 50, "b"],
    );
    assert.deepEqual(
        [highest.label, highest.edge, highest.x2, highest.y2, highest.title],
        ["max 100.0 chars/token", "top", 1, 100, "a"],
    );
});

test("tokens vs characters: one ray when the models need the same chars per token", () => {
    const { scatter } = build([
        stats("a", { mean: 90, median_tps: 10, median_cps: 40 }),
        stats("b", { mean: 60, median_tps: 20, median_cps: 80 }),
    ]);

    assert.deepEqual(scatter.rays.map((r) => r.label), ["4.0 chars/token"]);
});

test("answers by category: counted like the scores, so the bar and the pass number agree", () => {
    const answers = [
        answer("a", 95),
        answer("a", 95),
        answer("a", 80, { category: "acceptable" }),
        answer("a", 5, { category: "garbage" }),
        answer("a", null, { status: "generation_error", category: null }),
        answer("a", 95, { status: "truncated" }),
        answer("a", null, { status: "judge_error", category: null }),
    ];
    const questions = [
        question("q1", answers),
        // no reference: left out of the scores, so left out of the bar
        question("q2", [answer("a", 40, { category: "instruction_violation" })], {
            no_reference: true,
        }),
    ];

    const { categories } = build([stats("a", { mean: 90 })], questions);
    const [bar] = categories.bars;

    assert.deepEqual(
        bar.segments.map((s) => [s.label, s.count, s.cls]),
        [
            ["perfect solution", 2, "bg-fg"],
            ["generally acceptable", 1, "bg-fg/65"],
            ["garbage", 1, "bg-fg/8"],
            ["truncated", 1, "border border-fg-muted"],
            ["generation error", 1, "bg-warn"],
        ],
    );
    // 6 counted answers, 3 of them pass
    assert.equal(bar.passText, "50% pass");
    assert.equal(Math.round(bar.segments[0].pct), 33);
    assert.equal(categories.threshold, 70);
    assert.deepEqual(
        categories.legend.map((l) => l.label),
        [
            "perfect solution",
            "generally acceptable",
            "violation of instructions",
            "broken logic",
            "garbage",
            "truncated",
            "generation error",
        ],
    );
    assert.deepEqual(categories.legend[0], { label: "perfect solution", cls: "bg-fg" });
});

test("answers by category: a model without counted answers has an empty bar", () => {
    const { categories } = build([stats("a", { mean: 90 })], [
        question("q1", [answer("a", null, { status: "judge_error", category: null })]),
    ]);

    assert.deepEqual(categories.bars[0].segments, []);
    assert.equal(categories.bars[0].passText, "–");
});

test("hardest questions: lowest mean first, errors count as 0, the best model named", () => {
    const models = [stats("a", { mean: 90 }), stats("b", { mean: 60 })];
    const ranks = overview.rankModels(models, null);
    const questions = [
        question("q1", [answer("a", 90), answer("b", 80)]),
        question("q2", [answer("a", 20), answer("b", 40)]),
        question("q3", [answer("a", null, { status: "generation_error" }), answer("b", 60)]),
        question("q4", [answer("a", 10), answer("b", 10)], { no_reference: true }),
        question("q5", [answer("a", null, { status: "judge_error" })]),
    ];

    const rows = details.buildHardest(questions, same, ranks, THRESHOLDS);

    assert.deepEqual(
        rows.map((r) => [r.id, r.mean, r.min, r.max, r.passed, r.best?.model]),
        [
            ["q2", 30, 20, 40, "0/2", "b"],
            ["q3", 30, 0, 60, "0/2", "b"],
            ["q1", 85, 80, 90, "2/2", "a"],
        ],
    );
    assert.equal(rows[0].best?.rank.text, "02");
    assert.ok(rows[0].anchor.startsWith("question-"));
});

test("hardest questions: a truncated answer cannot pass, and the list is cut", () => {
    const models = [stats("a", { mean: 90 })];
    const ranks = overview.rankModels(models, null);
    const many = Array.from({ length: 8 }, (_, i) => question(`q${i + 1}`, [answer("a", 50 + i)]));

    assert.deepEqual(
        details.buildHardest(
            [question("q1", [answer("a", 95, { status: "truncated" })])],
            same,
            ranks,
            THRESHOLDS,
        )[0].passed,
        "0/1",
    );
    assert.equal(details.buildHardest(many, same, ranks, THRESHOLDS).length, 5);
    assert.equal(details.buildHardest(many, same, ranks, THRESHOLDS, 2).length, 2);
});

const LOCAL = { id: "local", kind: "ollama", runtime: { name: "ollama", version: "0.21.0" } };

function runData(extra: Record<string, unknown> = {}): any {
    return {
        judge_model: "j",
        judge_provider: "local",
        mode: "local",
        status: "completed",
        progress: { done: 16, total: 16 },
        candidates: ["a", "b"],
        base_rationale: "",
        finished_at: "2026-10-31T20:09:00",
        summary: { models: [stats("a"), stats("b")] },
        questions_results: [{}, {}, {}],
        run: {
            started_at: "2026-10-31T17:42:00",
            lmao_version: "2.4.0",
            providers: [LOCAL],
        },
        settings: {
            judge: { temperature: 0, seed: 42, context_length: 8192, max_output_tokens: 1000, think: false },
            candidates: { a: { max_output_tokens: 1000, think: false }, b: { max_output_tokens: 1000, think: false } },
        },
        ...extra,
    };
}

test("buildRunLines: the facts of the run and its generation parameters", () => {
    assert.deepEqual(details.buildRunLines(runData()), [
        "started 2026-10-31 17:42 · finished 20:09 · took 2 h 27 min · backend ollama 0.21.0 · lmao v2.4.0 · judge j (local) · 2 candidates · 3 questions · 16 steps",
        "candidates: temperature and seed are model defaults · max_output_tokens 1000 · think false | judge: temperature 0 · seed 42 · context_length 8192 · max_output_tokens 1000 · think false",
    ]);
});

test("buildRunLines: judge places, singular nouns and short durations", () => {
    const data = runData({
        judge_provider: "openai",
        finished_at: "2026-10-31T17:42:45",
        summary: { models: [stats("a")] },
        questions_results: [{}],
    });

    const [line] = details.buildRunLines(data);

    assert.ok(line.includes("took 45 s"));
    assert.ok(line.includes("judge j (openai)"));
    assert.ok(line.endsWith("1 candidate · 1 question · 4 steps"));
});

test("buildRunLines names the backend of every provider, once", () => {
    const run = (providers: unknown[]) => ({ started_at: "2026-10-31T17:42:00", lmao_version: null, providers });
    const text = (providers: unknown[]) => details.buildRunLines(runData({ run: run(providers) }))[0];

    // an openai-compatible judge reports no engine: the declared kind is named
    assert.ok(
        text([LOCAL, { id: "openai", kind: "openai_compat", runtime: { name: null, version: null } }]).includes(
            "backends ollama 0.21.0 + openai-compatible api",
        ),
    );
    // the same engine behind two providers is one backend
    assert.ok(
        text([LOCAL, { id: "ollama-cloud", kind: "ollama_cloud", runtime: { name: "ollama", version: "0.21.0" } }]).includes(
            "backend ollama 0.21.0 ·",
        ),
    );
    // no version: just the engine
    assert.ok(text([{ id: "local", kind: "ollama", runtime: { name: "ollama", version: null } }]).includes("backend ollama ·"));
    assert.ok(!text([]).includes("backend"));
});

test("buildRunLines lists every parameter, the known ones first", () => {
    const data = runData({
        settings: {
            judge: { top_k: 40, min_p: 0.05, temperature: 0 },
            candidates: { a: { temperature: 0.2, seed: 7 }, b: { temperature: 0.2, seed: 7 } },
        },
    });

    assert.equal(
        details.buildRunLines(data)[1],
        "candidates: temperature 0.2 · seed 7 | judge: temperature 0 · top_k 40 · min_p 0.05",
    );
});

test("buildRunLines: candidates with different parameters are said to differ", () => {
    const data = runData({
        settings: {
            judge: { temperature: 0 },
            candidates: { a: { max_output_tokens: 1000 }, b: { max_output_tokens: 2000, top_k: 40 } },
        },
    });

    assert.equal(
        details.buildRunLines(data)[1],
        "candidates: parameters differ between candidates | judge: temperature 0",
    );
});

test("disk size: GB on disk, lower is better, a cloud model is a dash", () => {
    const { size } = build(
        three({ a: { size_bytes: 2e9 }, b: { size_bytes: 5e9 }, c: { size_bytes: null } }),
    );

    assert.deepEqual(
        size.bars.map((b) => [b.model, b.text, Math.round(b.width)]),
        [
            ["a", "2.0 · best", 40],
            ["b", "5.0", 100],
            ["c", "–", 0],
        ],
    );
    assert.equal(size.medianText, "3.5");
});

test("score distribution: p25–p75, so a 0 and a 100 do not make every model look the same", () => {
    const a = [0, 40, 60, 80, 100];
    const b = [100, 100, 100, 100, 0];
    const questions = a.map((score, i) =>
        question(`q${i + 1}`, [answer("a", score), answer("b", b[i])]),
    );

    const { spread } = build(three(), questions);

    assert.deepEqual(
        spread.points.map((p) => [p.model, Math.round(p.left), p.low, p.high, p.median, p.mean, p.min, p.max]),
        [
            ["a", 17, 40, 80, 60, 56, 0, 100],
            ["b", 50, 100, 100, 100, 80, 0, 100],
        ],
    );
    assert.deepEqual(spread.missing, ["c"]);
    assert.deepEqual(
        spread.yTicks.map((t) => [t.text, t.pos]),
        [["0", 0], ["25", 25], ["50", 50], ["75", 75], ["100", 100]],
    );
    assert.ok(spread.points[0].title.includes("p25–p75 40–80"));
});

test("score distribution counts answers like the scores: errors are 0, a truncated answer cannot pass", () => {
    const questions = [
        question("q1", [answer("a", 90)]),
        question("q2", [answer("a", null, { status: "generation_error", category: null })]),
        question("q3", [answer("a", 95, { status: "truncated" })]),
        // no reference and a judge error are left out
        question("q4", [answer("a", 10)], { no_reference: true }),
        question("q5", [answer("a", null, { status: "judge_error", category: null })]),
    ];

    const { spread } = build([stats("a", { mean: 53 })], questions);
    const [p] = spread.points;

    assert.deepEqual(
        [p.low, p.median, p.high, p.mean, p.min, p.max],
        [34.5, 69, 79.5, 53, 0, 90],
    );
    assert.ok(p.title.endsWith("3 answers"));
});

test("score distribution: a model without a counted answer is listed, not plotted", () => {
    const { spread } = build([stats("a", { mean: null })], [
        question("q1", [answer("a", null, { status: "judge_error", category: null })]),
    ]);

    assert.deepEqual(spread.points, []);
    assert.deepEqual(spread.missing, ["a"]);
});

test("the pass bound and the pass-rate line come from the results, not from the code", () => {
    const strict = { ...THRESHOLDS, pass_min_score: 90, pass_rate: 0.8 };
    const models = [stats("a", { mean: 90 })];
    const ranks = overview.rankModels(models, null);
    const questions = [question("q1", [answer("a", 80)]), question("q2", [answer("a", 95)])];

    const hardest = details.buildHardest(questions, same, ranks, strict);
    const { categories } = details.buildDetails(models, same, ranks, questions, strict);

    assert.deepEqual(
        hardest.map((r) => [r.id, r.passed]),
        [
            ["q1", "0/1"],
            ["q2", "1/1"],
        ],
    );
    assert.equal(categories.threshold, 80);
});

test("a truncated answer is capped just below the pass bound of the results", () => {
    const strict = { ...THRESHOLDS, pass_min_score: 90 };
    const models = [stats("a", { mean: 90 })];
    const ranks = overview.rankModels(models, null);
    const questions = [question("q1", [answer("a", 95, { status: "truncated" })])];

    const { spread } = details.buildDetails(models, same, ranks, questions, strict);

    assert.equal(spread.points[0].max, 89);
});

test("buildRunLines names the provider of the judge, and a cloud model of an ollama", () => {
    const where = (judge_model: string, judge_provider: string) =>
        details.buildRunLines(runData({ judge_model, judge_provider }))[0];

    assert.ok(where("j", "local").includes("judge j (local)"));
    assert.ok(where("gpt-oss:120b-cloud", "local").includes("judge gpt-oss:120b-cloud (local · cloud)"));
    assert.ok(where("cloud:7b", "local").includes("judge cloud:7b (local)"));
    // a provider that the run does not know is named by its id
    assert.ok(where("j", "gone").includes("judge j (gone)"));
});

test("buildRunModels: what the server told, and only when it adds to the models table", () => {
    const model = (fields: Record<string, unknown> = {}): any => ({
        provider: "llamacpp",
        model: "m",
        digest: null,
        quantization: null,
        size_bytes: null,
        memory_bytes: null,
        vram_bytes: null,
        n_ctx: null,
        ...fields,
    });

    assert.deepEqual(details.buildRunModels([model({ size_bytes: 5e9 })], same), []);
    assert.deepEqual(
        details.buildRunModels(
            [model({ quantization: "Q4_K - Medium", size_bytes: 485452288, n_ctx: 2048 }), model({ model: "n" })],
            same,
        ),
        [
            { model: "m", short: "m", provider: "llamacpp", quantization: "Q4_K - Medium", size: "0.5", context: "2048" },
            { model: "n", short: "n", provider: "llamacpp", quantization: "–", size: "–", context: "–" },
        ],
    );
});
