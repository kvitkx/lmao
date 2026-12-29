import assert from "node:assert/strict";
import test from "node:test";

import { nextTheme, parseTheme } from "../../frontend/theme.ts";

test("parseTheme falls back to auto", () => {
    assert.equal(parseTheme("light"), "light");
    assert.equal(parseTheme("blue"), "auto");
    assert.equal(parseTheme(undefined), "auto");
});

test("nextTheme cycles through all three", () => {
    assert.equal(nextTheme("auto"), "light");
    assert.equal(nextTheme("light"), "dark");
    assert.equal(nextTheme("dark"), "auto");
});
