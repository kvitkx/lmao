import assert from "node:assert/strict";
import test from "node:test";

import * as lib from "../../frontend/params.ts";

const entry = (fields: Partial<lib.RegistryEntry>): lib.RegistryEntry => ({
    scope: "candidate",
    key: "temperature",
    type: "float",
    default: null,
    bounds: [0, null],
    label: "Temperature",
    description: "d",
    level: "run",
    ...fields,
});

const REGISTRY: lib.RegistryEntry[] = [
    entry({ key: "max_output_tokens", type: "int", default: 1000, bounds: [1, null], label: "Max output tokens" }),
    entry({ key: "temperature" }),
    entry({ key: "think", type: "bool", default: false, bounds: null, label: "Thinking" }),
    entry({ scope: "judge", key: "seed", type: "int", default: 42, bounds: null, label: "Judge seed" }),
    entry({ scope: "scoring", key: "pass_rate", default: 0.7, bounds: [0, 1], label: "Pass rate threshold" }),
    entry({ scope: "execution", key: "workers", type: "int", default: 4, bounds: [1, null], label: "Cloud workers", level: "server" }),
    entry({ scope: "execution", key: "retries", type: "int", default: null, bounds: [0, null], label: "Judge retries" }),
];

const groups = lib.paramGroups(REGISTRY);

test("paramGroups: the run-level entries by scope, in the order of the form", () => {
    assert.deepEqual(
        groups.map((g) => [g.title, g.fields.map((f) => f.id)]),
        [
            ["candidates", ["candidate.max_output_tokens", "candidate.temperature", "candidate.think"]],
            ["judge", ["judge.seed"]],
            ["scoring", ["scoring.pass_rate"]],
            ["execution", ["execution.retries"]], // workers is a server value
        ],
    );
    assert.deepEqual(
        groups[0].fields.map((f) => [f.name, f.placeholder]),
        [
            ["max output tokens", "1000"],
            ["temperature", "default"],
            ["thinking", "false"],
        ],
    );
    assert.deepEqual(lib.paramGroups([]), []);
});

test("emptyValues: numbers are blank, switches show their default", () => {
    assert.deepEqual(lib.emptyValues(groups), {
        "candidate.max_output_tokens": "",
        "candidate.temperature": "",
        "candidate.think": false,
        "judge.seed": "",
        "scoring.pass_rate": "",
        "execution.retries": "",
    });
});

test("readParams: untouched defaults send nothing", () => {
    assert.deepEqual(lib.readParams(groups, lib.emptyValues(groups)), {
        payload: {},
        error: null,
        changed: 0,
    });
});

test("readParams sends only the values that differ from the default", () => {
    const values = {
        ...lib.emptyValues(groups),
        "candidate.max_output_tokens": " 2000 ",
        "candidate.temperature": "0,2",
        "candidate.think": true,
        "judge.seed": "42", // the default: not sent
        "scoring.pass_rate": "0.5",
        "execution.retries": "0",
    };

    assert.deepEqual(lib.readParams(groups, values), {
        payload: {
            candidate_params: { max_output_tokens: 2000, temperature: 0.2, think: true },
            scoring: { pass_rate: 0.5 },
            execution: { retries: 0 },
        },
        error: null,
        changed: 5,
    });
});

test("readParams names the first field that is not acceptable and leaves it out", () => {
    const values = {
        ...lib.emptyValues(groups),
        "candidate.max_output_tokens": "1.5",
        "candidate.temperature": "-1",
        "scoring.pass_rate": "2",
        "judge.seed": "7",
    };

    const result = lib.readParams(groups, values);

    assert.equal(result.error, "max output tokens: must be an integer, 1 or more.");
    assert.deepEqual(result.payload, { judge_params: { seed: 7 } });
    assert.equal(
        lib.readParams(groups, { ...values, "candidate.max_output_tokens": "" }).error,
        "temperature: must be a number, 0 or more.",
    );
    assert.equal(
        lib.readParams(groups, { ...lib.emptyValues(groups), "scoring.pass_rate": "2" }).error,
        "pass rate threshold: must be a number from 0 to 1.",
    );
    assert.equal(
        lib.readParams(groups, { ...lib.emptyValues(groups), "judge.seed": "abc" }).error,
        "judge seed: must be an integer.",
    );
});

test("paramsFromForm fills the form from an imported project", () => {
    const values = lib.paramsFromForm(groups, {
        candidate_params: { temperature: 0.2, think: true },
        scoring: { pass_rate: 0.5 },
        execution: { retries: 1 },
    });

    assert.equal(values["candidate.temperature"], "0.2");
    assert.equal(values["candidate.think"], true);
    assert.equal(values["scoring.pass_rate"], "0.5");
    assert.equal(values["execution.retries"], "1");
    assert.equal(values["judge.seed"], "");
    assert.equal(lib.readParams(groups, values).changed, 4);
});

test("launchOnly: llama.cpp takes the context window from the server, only in its own scope", () => {
    const field = (scope: string, key: string) => ({ scope, key });
    const kinds = (candidate: lib.ScopeKinds["candidate"], judge: lib.ScopeKinds["judge"]) => ({
        candidate,
        judge,
    });

    assert.equal(lib.launchOnly(field("candidate", "context_length"), kinds("llama_cpp", "ollama")), true);
    assert.equal(lib.launchOnly(field("judge", "context_length"), kinds("llama_cpp", "ollama")), false);
    assert.equal(lib.launchOnly(field("judge", "context_length"), kinds("ollama", "llama_cpp")), true);
    assert.equal(lib.launchOnly(field("candidate", "temperature"), kinds("llama_cpp", "llama_cpp")), false);
    assert.equal(lib.launchOnly(field("scoring", "context_length"), kinds("llama_cpp", "llama_cpp")), false);
    assert.equal(lib.launchOnly(field("candidate", "context_length"), kinds(null, null)), false);
});

test("readParams leaves out what is skipped and does not count it", () => {
    const withContext = lib.paramGroups([
        ...REGISTRY,
        entry({ key: "context_length", type: "int", default: null, bounds: [1, null], label: "Context length" }),
    ]);
    const values = {
        ...lib.emptyValues(withContext),
        "candidate.context_length": "4096",
        "candidate.max_output_tokens": "2000",
    };
    const skip = lib.launchOnlyIds(withContext, { candidate: "llama_cpp", judge: null });

    assert.deepEqual(lib.readParams(withContext, values, skip), {
        payload: { candidate_params: { max_output_tokens: 2000 } },
        error: null,
        changed: 1,
    });
    assert.equal(lib.readParams(withContext, values).changed, 2);
});
