import assert from "node:assert/strict";
import test from "node:test";

import { modeLabel } from "../../frontend/providers.ts";

test("modeLabel: a cloud model runs in parallel whatever the lane", () => {
    const host = { lane: "exclusive", confirmed: true } as Parameters<typeof modeLabel>[0];
    assert.equal(modeLabel(host, false), "exclusive · one at a time");
    assert.equal(modeLabel(host, true), "parallel");
    assert.equal(modeLabel(null, false), "");
});
