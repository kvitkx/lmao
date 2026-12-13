import assert from "node:assert/strict";
import test from "node:test";

import * as lib from "../../frontend/remote.ts";

test("hostOf and isTls", () => {
    assert.equal(lib.hostOf("https://api.openai.com/v1"), "api.openai.com");
    assert.equal(lib.hostOf("http://localhost:1234/v1"), "localhost:1234");
    assert.equal(lib.hostOf("not a url"), "");
    assert.equal(lib.hostOf(null), "");
    assert.equal(lib.isTls("https://api.openai.com/v1"), true);
    assert.equal(lib.isTls("http://localhost:1234/v1"), false);
});

test("fmtCount, fmtRange and fmtMoney", () => {
    assert.deepEqual(
        [950, 1000, 1234, 18432, 1_300_000].map(lib.fmtCount),
        ["950", "1k", "1.2k", "18k", "1.3M"],
    );
    assert.equal(lib.fmtRange({ low: 12000, high: 31000 }, lib.fmtCount), "12k–31k");
    assert.equal(lib.fmtRange({ low: 18000, high: 18400 }, lib.fmtCount), "~18k");
    assert.deepEqual([0.0042, 0.12, 12.3456].map(lib.fmtMoney), ["0.0042", "0.120", "12.35"]);
});

const BUDGET: lib.Budget = {
    judge_calls: { references: 2, grades: 4, summary: 1, total: 7 },
    tokens: {
        input: { low: 12000, high: 12400 },
        output: { low: 600, high: 2000 },
        total: { low: 12600, high: 14400 },
    },
    sent_chars: { low: 48000, high: 50000 },
    leaves_machine: true,
    cost: { low: 0.0042, high: 0.12 },
};

test("budgetFigures: calls, tokens, cost and what is sent out", () => {
    assert.deepEqual(
        lib.budgetFigures(BUDGET, "gpt-4.1-mini").map((f) => [f.label, f.value, f.unit, f.caption]),
        [
            ["judge calls", "7", "", "2 refs · 4 grades · 1 summary"],
            ["tokens", "~14k", "", "in ~12k · out ~1.3k"],
            ["cost", "$0.062", "", "gpt-4.1-mini list price"],
            ["sent out", "4 answers", "", "graded blind, no names"],
        ],
    );
});

test("budgetFigures: no cost says why", () => {
    const unpriced = { ...BUDGET, cost: null };

    assert.equal(lib.budgetFigures(unpriced, "m")[2].caption, "set the prices of the provider");
    assert.deepEqual(
        [lib.budgetFigures(unpriced, null)[2].value, lib.budgetFigures(unpriced, null)[2].caption],
        ["–", "not priced"],
    );
});

test("budgetFigures keeps the exact range in the tooltip", () => {
    const [, tokens, cost, sent] = lib.budgetFigures(BUDGET, "m");

    assert.equal(tokens.title, "13k–14k tokens");
    assert.equal(cost.title, "$0.0042–$0.120");
    assert.equal(sent.title, "48k–50k characters");
});

test("routeOf: nothing while the data stays here, the host and the transport when it leaves", () => {
    const api = { leaves: true, cloud: false, private: false, baseUrl: "https://api.openai.com/v1" };

    assert.equal(lib.routeOf(null, 3, "local"), null);
    assert.equal(lib.routeOf({ ...api, leaves: false }, 3, "local"), null);
    assert.deepEqual(lib.routeOf(api, 3, "local"), {
        from: "candidates · 3 · local",
        via: "lmao · blind grading",
        to: "judge · api.openai.com",
        secure: true,
        note: "internet · tls",
    });
    assert.equal(
        lib.routeOf({ ...api, private: true, baseUrl: "http://192.168.1.5:8000/v1" }, 1, "local")?.note,
        "network · no tls",
    );
    assert.equal(
        lib.routeOf({ ...api, private: true, baseUrl: "https://gpu-box.lan/v1" }, 1, "local")?.note,
        "network · tls",
    );
    assert.deepEqual(
        lib.routeOf({ leaves: true, cloud: true, private: true, baseUrl: "http://ollama:11434" }, 2, "local"),
        {
            from: "candidates · 2 · local",
            via: "lmao · blind grading",
            to: "judge · ollama cloud",
            secure: true,
            note: "internet · tls",
        },
    );
});

test("preflightMeta joins the detail and the time, judgeLatency reads the model list", () => {
    const check = (key: string, detail: string, ms: number | null): lib.PreflightCheck => ({
        key,
        label: key,
        state: "done",
        detail,
        ms,
    });

    assert.equal(lib.preflightMeta(check("usage", "20 in · 5 out", null)), "20 in · 5 out");
    assert.equal(lib.preflightMeta(check("models", "1 listed", 142)), "1 listed · 142 ms");
    assert.equal(lib.judgeLatency({ ok: true, checks: [check("models", "1 listed", 142)] }), 142);
    assert.equal(lib.judgeLatency({ ok: true, checks: [check("models", "x", null)] }), null);
    assert.equal(lib.judgeLatency(null), null);
});

test("previewText lays out the request like a request", () => {
    const preview: lib.Preview = {
        method: "POST",
        url: "https://x/v1/chat/completions",
        headers: { "Content-Type": "application/json", Authorization: "Bearer ***" },
        body: { model: "m" },
        curl: "",
        leaves_machine: true,
    };

    assert.equal(
        lib.previewText(preview),
        'POST https://x/v1/chat/completions\nContent-Type: application/json\nAuthorization: Bearer ***\n\n{\n  "model": "m"\n}',
    );
});
