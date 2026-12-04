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
    ollama: {
        base_url: "http://ollama:11434",
        saved: null,
        env: "OLLAMA_BASE_URL",
        env_value: "http://ollama:11434",
        default: "http://localhost:11434",
    },
    execution: { timeout_s: null, workers: 2 },
    registry: REGISTRY,
};

test("limitFields are the server-level numbers only", () => {
    assert.deepEqual(lib.limitFields(REGISTRY).map((e) => e.key), ["workers", "timeout_s"]);
});

test("settingsForm shows only what was saved: an empty field follows the environment", () => {
    assert.deepEqual(lib.settingsForm(SETTINGS), { ollama_base_url: "", timeout_s: "", workers: "2" });
    assert.deepEqual(lib.settingsForm(null), { ollama_base_url: "", timeout_s: "", workers: "" });
});

test("settingsBody trims, reads numbers and sends null for an empty field", () => {
    assert.deepEqual(
        lib.settingsBody({ ollama_base_url: " http://h:11434 ", timeout_s: " 300 ", workers: "" }, REGISTRY),
        { ollama_base_url: "http://h:11434", timeout_s: 300, workers: null },
    );
    assert.deepEqual(lib.settingsBody(lib.settingsForm(null), REGISTRY), {
        ollama_base_url: null,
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
    const base = { ollama_base_url: "", timeout_s: "", workers: "" };

    fails({ ...base, workers: "0" }, "cloud workers: must be an integer, 1 or more.");
    fails({ ...base, timeout_s: "1.5" }, "call timeout (s): must be an integer, 1 or more.");
    fails({ ...base, timeout_s: "x" }, "call timeout (s): must be an integer, 1 or more.");
});

test("the base url field says where an empty value comes from", () => {
    assert.equal(lib.ollamaPlaceholder(SETTINGS), "http://ollama:11434");
    assert.equal(
        lib.ollamaHint(SETTINGS),
        "empty = OLLAMA_BASE_URL (http://ollama:11434) · default http://localhost:11434",
    );
    const bare = { ...SETTINGS, ollama: { ...SETTINGS.ollama, env_value: null } };
    assert.equal(lib.ollamaPlaceholder(bare), "http://localhost:11434");
    assert.equal(
        lib.ollamaHint(bare),
        "empty = OLLAMA_BASE_URL, not set · default http://localhost:11434",
    );
    assert.equal(lib.ollamaHint(null), "");
});

test("settingsStatus: testing, not tested, reachable and unreachable", () => {
    const ok = { ok: true, ms: 12, version: "0.40.18", models: 3, url: "http://o:11434" };

    assert.deepEqual(lib.settingsStatus(null, true), { dot: true, tone: "text-fg", text: "testing…" });
    assert.equal(lib.settingsStatus(null, false).text, "not tested yet");
    assert.equal(lib.settingsStatus(ok, false).text, "reachable · 12 ms · ollama 0.40.18 · 3 models");
    assert.equal(lib.settingsStatus({ ...ok, models: 1, version: null }, false).text, "reachable · 12 ms · 1 model");
    assert.deepEqual(lib.settingsStatus({ ...ok, ok: false }, false), {
        dot: false,
        tone: "text-warn",
        text: "http://o:11434 does not answer: is ollama running?",
    });
});
