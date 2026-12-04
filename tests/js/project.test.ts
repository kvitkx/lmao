import assert from "node:assert/strict";
import test from "node:test";

import * as lib from "../../frontend/project.ts";

const project = (fields: Partial<lib.ImportedProject> = {}): lib.ImportedProject => ({
    judge: "j",
    judge_provider: "ollama",
    candidates: ["a", "b"],
    base_rationale: "",
    test_cases: [],
    candidate_params: {},
    judge_params: {},
    scoring: {},
    execution: {},
    notes: ["from the file"],
    ...fields,
});

test("formCase keeps the question id of the file", () => {
    assert.deepEqual(
        lib.formCase({ id: "en-fact", tag: "t", question: "Q", specific_rationale: "R", reference: "A" }),
        { qid: "en-fact", tag: "t", question: "Q", rationale: "R", reference: "A" },
    );
});

test("planImport selects the installed local judge and candidates, and says what is missing", () => {
    const plan = lib.planImport(project(), ["j", "a"], ["j"], null);

    assert.deepEqual(plan, {
        judge: "j",
        selected: ["a"],
        notes: ["from the file", "not installed: b"],
    });
});

test("planImport leaves the judge alone when it is not installed", () => {
    const plan = lib.planImport(project(), ["a", "b"], [], null);

    assert.equal(plan.judge, null);
    assert.deepEqual(plan.notes, ["from the file", "judge j is not installed"]);
});

test("planImport: an openai judge is the saved connection, so only a different model is noted", () => {
    const openai = project({ judge_provider: "openai", candidates: ["a"] });

    assert.deepEqual(lib.planImport(openai, ["a"], [], "j").notes, ["from the file"]);
    assert.deepEqual(lib.planImport(openai, ["a"], [], null).notes, ["from the file"]);
    assert.deepEqual(lib.planImport(openai, ["a"], [], "gpt").notes, [
        "from the file",
        "the judge model of the file is j, the saved connection uses gpt",
    ]);
    assert.equal(lib.planImport(openai, ["a"], [], "").notes[1].endsWith("uses no model"), true);
    assert.equal(lib.planImport(openai, ["a"], [], "j").judge, null);
});
