import assert from "node:assert/strict";
import test from "node:test";

import * as lib from "../../frontend/project.ts";
import type { ModelEntry, Provider } from "../../frontend/providers.ts";

const project = (fields: Partial<lib.ImportedProject> = {}): lib.ImportedProject => ({
    judges: [{ id: "judge", provider: "local", model: "j", params: {} }],
    reference_judge: "judge",
    summary_judge: "judge",
    candidate_provider: "local",
    candidates: ["a", "b"],
    base_rationale: "",
    test_cases: [],
    candidate_params: {},
    scoring: {},
    execution: {},
    provider_issues: { local: "bound" },
    notes: ["from the file"],
    ...fields,
});

const host = (id: string, kind: Provider["kind"] = "ollama") => ({ id, kind }) as Provider;
const models = (...names: string[]): ModelEntry[] => names.map((name) => ({ name, cloud: false }));

test("formCase keeps the question id of the file", () => {
    assert.deepEqual(
        lib.formCase({ id: "en-fact", tag: "t", question: "Q", specific_rationale: "R", reference: "A" }),
        { qid: "en-fact", tag: "t", question: "Q", rationale: "R", reference: "A" },
    );
});

test("planImport selects the providers of the file, the installed judge and candidates, and says what is missing", () => {
    const plan = lib.planImport(project(), [host("local")], { local: models("j", "a") });

    assert.deepEqual(plan, {
        judgeProvider: "local",
        judge: "j",
        candidateProvider: "local",
        selected: ["a"],
        entries: [],
        notes: ["from the file", "not installed: b"],
    });
});

test("planImport leaves the judge model alone when it is not installed", () => {
    const plan = lib.planImport(project(), [host("local")], { local: models("a", "b") });

    assert.equal(plan.judgeProvider, "local");
    assert.equal(plan.judge, null);
    assert.deepEqual(plan.notes, ["from the file", "judge j is not installed"]);
});

test("planImport trusts the names of the file while a provider has no list yet", () => {
    const plan = lib.planImport(project(), [host("local")], {});

    assert.equal(plan.judge, "j");
    assert.deepEqual(plan.selected, ["a", "b"]);
    assert.deepEqual(plan.notes, ["from the file"]);
});

test("planImport names a provider that is missing or in conflict once and selects nothing of it", () => {
    const missing = lib.planImport(project({ provider_issues: { local: "missing" } }), [], {});
    const conflict = lib.planImport(project({ provider_issues: { local: "conflict" } }), [host("local")], {});

    assert.deepEqual(missing, {
        judgeProvider: null,
        judge: null,
        candidateProvider: null,
        selected: [],
        entries: [],
        notes: ["from the file", "provider local of the file is not connected"],
    });
    assert.deepEqual(conflict.notes, [
        "from the file",
        "provider local of the file is another kind or at another address than the connected one",
    ]);
    assert.equal(conflict.judgeProvider, null);
});

test("planImport: an api judge is named by hand, so its list does not decide", () => {
    const plan = lib.planImport(
        project({
            judges: [{ id: "judge", provider: "openai", model: "gpt-4.1-mini", params: {} }],
            provider_issues: { openai: "bound", local: "bound" },
        }),
        [host("local"), host("openai", "openai_compat")],
        { openai: models("other"), local: models("a", "b") },
    );

    assert.equal(plan.judgeProvider, "openai");
    assert.equal(plan.judge, "gpt-4.1-mini");
    assert.deepEqual(plan.selected, ["a", "b"]);
    assert.deepEqual(plan.notes, ["from the file"]);
});

test("planImport: the judge may be fine while the candidates' provider is not connected", () => {
    const plan = lib.planImport(
        project({ provider_issues: { local: "bound", vllm: "missing" }, candidate_provider: "vllm" }),
        [host("local")],
        { local: models("j") },
    );

    assert.equal(plan.judgeProvider, "local");
    assert.equal(plan.candidateProvider, null);
    assert.deepEqual(plan.selected, []);
    assert.deepEqual(plan.notes, ["from the file", "provider vllm of the file is not connected"]);
});

test("payloadCandidates: names unless an import brought entries", () => {
    const entries = [
        { id: "cold", model: "a", params: { temperature: 0 } },
        { id: "hot", model: "a", params: { temperature: 1 } },
    ];
    assert.deepEqual(lib.payloadCandidates(["a", "b"], []), ["a", "b"]);
    assert.deepEqual(lib.payloadCandidates(["b"], entries), ["b"]);
    assert.deepEqual(lib.payloadCandidates(["a", "b"], entries), [...entries, { model: "b" }]);
});

test("planImport keeps the entries of every usable provider", () => {
    const entries = [
        { id: "c1", model: "a", label: "a", provider: "local" },
        { id: "c2", model: "x", label: "x", provider: "api" },
    ];
    const plan = lib.planImport(
        project({
            candidate_entries: entries,
            provider_issues: { local: "bound", api: "bound" },
            notes: [],
        }),
        [host("local"), host("api", "openai_compat")],
        { local: models("j", "a") },
    );
    assert.deepEqual(plan.selected, ["a", "x"]);
    assert.deepEqual(plan.entries, entries);
    assert.deepEqual(plan.notes, ["also in the run: x on api"]);
});
