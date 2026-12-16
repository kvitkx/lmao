import assert from "node:assert/strict";
import test from "node:test";

import * as lib from "../../frontend/edits.ts";

test("candidateRows pairs the labels with their ids, in order, and skips a missing id", () => {
    const data: any = { candidates: ["a", "b", "c"], candidate_ids: ["c1", "c4"] };

    assert.deepEqual(lib.candidateRows(data, (m) => m.toUpperCase()), [
        { id: "c1", label: "a", short: "A" },
        { id: "c4", label: "b", short: "B" },
    ]);
    assert.deepEqual(lib.candidateRows(null), []);
});

test("candidateProviderOf reads the provider of the first answer", () => {
    const data: any = {
        questions_results: [{ results: [] }, { results: [{ provider: "vllm" }, { provider: "x" }] }],
    };

    assert.equal(lib.candidateProviderOf(data), "vllm");
    assert.equal(lib.candidateProviderOf({ questions_results: [] } as any), "");
    assert.equal(lib.candidateProviderOf(null), "");
});

test("addableModels leaves out the models that are candidates", () => {
    const models = [
        { name: "a", cloud: false },
        { name: "b", cloud: true },
    ];

    assert.deepEqual(lib.addableModels(models, ["a"]), [{ name: "b", cloud: true }]);
    assert.deepEqual(lib.addableModels(models, []), models);
});

test("the two grading modes are the ones the server knows, the default first", () => {
    assert.deepEqual(
        lib.GRADE_MODES.map((option) => option.value),
        ["regrade_all", "grade_remaining"],
    );
    assert.ok(lib.GRADE_MODES.every((option) => option.hint));
});
