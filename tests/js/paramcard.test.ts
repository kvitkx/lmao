import assert from "node:assert/strict";
import test from "node:test";

import { orderFields, readout, sliderValue } from "../../frontend/paramcard.ts";

test("orderFields follows the grid and keeps unknown keys last", () => {
    const keys = ["x", "top_p", "seed", "temperature"].map((key) => ({ key }));
    assert.deepEqual(orderFields(keys).map((f) => f.key), ["temperature", "seed", "top_p", "x"]);
});

test("readout shows two decimals, or the text", () => {
    assert.equal(readout("0.7"), "0.70");
    assert.equal(readout("default"), "default");
});

test("sliderValue never leaves the thumb to the browser", () => {
    assert.equal(sliderValue("default"), 0);
    assert.equal(sliderValue("0.7"), 0.7);
});
