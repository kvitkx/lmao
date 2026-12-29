import assert from "node:assert/strict";
import test from "node:test";

import { overrideEntries } from "../../frontend/overrides.ts";
import type { ParamField } from "../../frontend/params.ts";

const field = { key: "temperature", type: "float", label: "Temperature", default: 0, bounds: [0, 2] };
const fields = () => [field as unknown as ParamField];

test("an override equal to the default is still sent", () => {
    const { entries } = overrideEntries(["a", "b"], [], { a: { temperature: "0" } }, fields);
    assert.deepEqual(entries, [{ model: "a", params: { temperature: 0 } }]);
});

test("a bad override is named, variants are kept", () => {
    assert.match(overrideEntries(["a"], [], { a: { temperature: "9" } }, fields).error ?? "", /^a: /);
    const own = [{ model: "a", id: "x" }, { model: "a", id: "y" }];
    assert.deepEqual(overrideEntries(["a"], own, {}, fields).entries, own);
});
