import assert from "node:assert/strict";
import test from "node:test";

import { parseTheme } from "../../frontend/theme.ts";

test("parseTheme falls back to auto", () => {
    assert.equal(parseTheme("light"), "light");
    assert.equal(parseTheme("blue"), "auto");
    assert.equal(parseTheme(undefined), "auto");
});
