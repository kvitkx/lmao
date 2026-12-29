import assert from "node:assert/strict";
import test from "node:test";

import { clampWidth } from "../../frontend/sidebar.ts";

test("clampWidth keeps the panel usable", () => {
    assert.equal(clampWidth(100), 280);
    assert.equal(clampWidth(900), 560);
    assert.equal(clampWidth(0), 320);
    assert.equal(clampWidth(Number.NaN), 320);
});
