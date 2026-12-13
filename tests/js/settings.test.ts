import assert from "node:assert/strict";
import test from "node:test";

import type { RegistryEntry } from "../../frontend/params.ts";
import * as lib from "../../frontend/settings.ts";

const server = (key: string, label: string, default_: number): RegistryEntry => ({
    scope: "execution",
    key,
    type: "int",
    default: default_,
    bounds: [1, null],
    label,
    description: "d",
    level: "server",
});

const REGISTRY: RegistryEntry[] = [
    server("workers", "Cloud workers", 4),
    server("timeout_s", "Call timeout (s)", 600),
    { ...server("retries", "Judge retries", 0), level: "run" },
];

const SETTINGS: lib.ServerSettings = {
    execution: { timeout_s: null, workers: 2 },
    registry: REGISTRY,
};

test("limitFields are the server-level numbers only", () => {
    assert.deepEqual(lib.limitFields(REGISTRY).map((e) => e.key), ["workers", "timeout_s"]);
});

test("settingsForm shows only what was saved: an empty field means the default", () => {
    assert.deepEqual(lib.settingsForm(SETTINGS), { timeout_s: "", workers: "2" });
    assert.deepEqual(lib.settingsForm(null), { timeout_s: "", workers: "" });
});

test("settingsBody trims, reads numbers and sends null for an empty field", () => {
    assert.deepEqual(lib.settingsBody({ timeout_s: " 300 ", workers: "" }, REGISTRY), {
        timeout_s: 300,
        workers: null,
    });
    assert.deepEqual(lib.settingsBody(lib.settingsForm(null), REGISTRY), {
        timeout_s: null,
        workers: null,
    });
});

test("settingsBody rejects a number the server would reject", () => {
    const fails = (form: lib.SettingsForm, message: string) =>
        assert.throws(
            () => lib.settingsBody(form, REGISTRY),
            (e: unknown) => e instanceof lib.SettingsFormError && e.message === message,
        );
    const base = { timeout_s: "", workers: "" };

    fails({ ...base, workers: "0" }, "cloud workers: must be an integer, 1 or more.");
    fails({ ...base, timeout_s: "1.5" }, "call timeout (s): must be an integer, 1 or more.");
    fails({ ...base, timeout_s: "x" }, "call timeout (s): must be an integer, 1 or more.");
});
