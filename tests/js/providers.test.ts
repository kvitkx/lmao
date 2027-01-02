import assert from "node:assert/strict";
import test from "node:test";

import * as lib from "../../frontend/providers.ts";

const provider = (fields: Partial<lib.Provider> = {}): lib.Provider => ({
    id: "vllm",
    kind: "openai_compat",
    label: "vllm",
    base_url: "http://localhost:8000/v1",
    source: "user",
    locked: false,
    exposure: "loopback",
    private: true,
    lane: "exclusive",
    group: "this_host",
    lane_override: null,
    url_saved: false,
    confirmed: true,
    cloud_confirmed: null,
    key: { source: "file", last4: "1234", env: "LMAO_SECRET_VLLM" },
    price_in: null,
    price_out: null,
    can: { list: true, load: false, unload: false, meter: false },
    ...fields,
});

// A provider of the environment: the Ollama of the Compose network.
const env = (fields: Partial<lib.Provider> = {}): lib.Provider =>
    provider({
        id: "local",
        kind: "ollama",
        label: "local",
        base_url: "http://ollama:11434",
        source: "env",
        locked: true,
        exposure: "host",
        cloud_confirmed: false,
        key: { source: null, last4: "", env: "LMAO_SECRET_LOCAL" },
        can: { list: true, load: false, unload: true, meter: true },
        ...fields,
    });

const tags = (badges: lib.Badge[]) => badges.map((b) => [b.text, b.tone]);

test("hostingOf tells local models from the internet, whatever the lane", () => {
    assert.equal(lib.hostingOf(provider()), "local");
    assert.equal(lib.hostingOf(provider({ private: false, lane: "parallel" })), "internet");
});

test("providerBadges: kind, origin, hosting, lane and what is not confirmed", () => {
    assert.deepEqual(tags(lib.providerBadges(provider())), [
        ["openai-compatible", "muted"],
        ["local", "muted"],
        ["exclusive", "muted"],
    ]);
    assert.deepEqual(tags(lib.providerBadges(env())), [
        ["ollama", "muted"],
        ["compose", "muted"],
        ["local", "muted"],
        ["exclusive", "muted"],
    ]);
    const api = provider({
        base_url: "https://api.openai.com/v1",
        private: false,
        exposure: "network",
        lane: "parallel",
        lane_override: "parallel",
        confirmed: false,
    });
    assert.deepEqual(tags(lib.providerBadges(api)), [
        ["openai-compatible", "muted"],
        ["internet", "muted"],
        ["parallel", "fg"],
        ["unconfirmed", "warn"],
    ]);
});

test("originOf: compose for a service name, env for another address, none once the URL is the user's", () => {
    assert.equal(lib.originOf(env()), "compose");
    assert.equal(lib.originOf(env({ base_url: "http://host.docker.internal:11434" })), "env");
    assert.equal(lib.originOf(env({ base_url: "http://localhost:11434", exposure: "loopback" })), "env");
    assert.equal(lib.originOf(env({ url_saved: true, base_url: "http://gpu-box:11434" })), null);
    assert.equal(lib.originOf(provider()), null);
});

test("modelBadges: only a cloud model is tagged, and its route may be unconfirmed", () => {
    const cloud = { name: "gpt-oss:120b-cloud", cloud: true };

    assert.deepEqual(lib.modelBadges(env(), { name: "llama3:8b", cloud: false }), []);
    assert.deepEqual(tags(lib.modelBadges(env(), cloud)), [
        ["cloud", "fg"],
        ["parallel", "muted"],
        ["unconfirmed", "warn"],
    ]);
    assert.deepEqual(tags(lib.modelBadges(env({ cloud_confirmed: true }), cloud)), [
        ["cloud", "fg"],
        ["parallel", "muted"],
    ]);
});

test("pendingConfirmation asks what the server would: the destination, then the cloud route", () => {
    const cloud = { name: "gpt-oss:120b-cloud", cloud: true };

    assert.deepEqual(lib.pendingConfirmation(provider({ confirmed: false }), null), {
        provider: "vllm",
        what: "url",
        url: "http://localhost:8000/v1",
    });
    assert.deepEqual(lib.pendingConfirmation(env(), cloud), {
        provider: "local",
        what: "cloud",
        url: "https://ollama.com",
    });
    assert.equal(lib.pendingConfirmation(env(), { name: "llama3:8b", cloud: false }), null);
    assert.equal(lib.pendingConfirmation(env({ cloud_confirmed: true }), cloud), null);
    assert.equal(lib.pendingConfirmation(provider({ cloud_confirmed: null }), cloud), null);
});

test("parseConfirmation reads only a 409 confirmation_required", () => {
    const body = {
        code: "confirmation_required",
        provider: "openai",
        what: "cloud",
        url: "https://ollama.com",
        error: "Confirm.",
    };

    assert.deepEqual(lib.parseConfirmation(409, body), {
        provider: "openai",
        what: "cloud",
        url: "https://ollama.com",
    });
    assert.equal(lib.parseConfirmation(409, { ...body, what: undefined })?.what, "url");
    assert.equal(lib.parseConfirmation(400, body), null);
    assert.equal(lib.parseConfirmation(409, { code: "locked" }), null);
    assert.equal(lib.parseConfirmation(409, null), null);
});

test("confirmNotice words the two confirmations", () => {
    assert.deepEqual(
        lib.confirmNotice({ provider: "openai", what: "url", url: "https://api.openai.com/v1" }, "openai", null),
        {
            title: "confirm where openai sends its calls",
            lines: [
                "https://api.openai.com/v1",
                "questions, criteria, reference answers and candidate answers are sent there. the key is bound to this address.",
            ],
            button: "confirm destination",
        },
    );
    assert.deepEqual(
        lib.confirmNotice({ provider: "local", what: "cloud", url: "https://ollama.com" }, "local", "gpt-oss:120b-cloud"),
        {
            title: "gpt-oss:120b-cloud runs in the ollama cloud",
            lines: [
                "prompts and answers leave this machine through https://ollama.com, although this ollama is local.",
            ],
            button: "confirm cloud route",
        },
    );
    assert.equal(
        lib.confirmNotice({ provider: "local", what: "cloud", url: "https://ollama.com" }, "local", null).title,
        "cloud models run in the ollama cloud",
    );
});

test("the picker adapts to what is connected and offers only what can still be added", () => {
    assert.equal(lib.pickerMode([]), "none");
    assert.equal(lib.pickerMode([env()]), "single");
    assert.equal(lib.pickerMode([env(), provider()]), "several");
    assert.deepEqual(
        lib.addableKinds([
            { name: "ollama", single: true, connected: true, addable: false },
            { name: "llama_cpp", single: true, connected: false, addable: true },
            { name: "openai_compat", single: false, connected: true, addable: true },
        ]),
        ["llama_cpp", "openai_compat"],
    );
});

test("providerMeta: address, origin, key and prices", () => {
    assert.equal(lib.providerMeta(env()), "http://ollama:11434 · from the environment");
    assert.equal(
        lib.providerMeta(env({ url_saved: true, base_url: "http://gpu-box:11434" })),
        "http://gpu-box:11434 · saved url",
    );
    assert.equal(lib.providerMeta(provider()), "http://localhost:8000/v1 · key ••••1234");
    assert.equal(
        lib.providerMeta(provider({ price_in: 0.4, price_out: 1.6 })),
        "http://localhost:8000/v1 · key ••••1234 · $0.4 in · $1.6 out per 1M tokens",
    );
    assert.equal(
        lib.providerMeta(provider({ key: { source: "env", last4: "", env: "LMAO_SECRET_VLLM" } })),
        "http://localhost:8000/v1 · key from LMAO_SECRET_VLLM",
    );
    assert.equal(
        lib.providerMeta(provider({ key: { source: "file", last4: "", env: "X" } })),
        "http://localhost:8000/v1 · key saved",
    );
    assert.equal(
        lib.providerMeta(provider({ kind: "llama_cpp", key: { source: null, last4: "", env: "X" } })),
        "http://localhost:8000/v1 · no key",
    );
});

test("every provider can be tested and edited, only one of the user can be removed", () => {
    assert.deepEqual(lib.providerActions(provider()), ["test", "edit", "remove"]);
    assert.deepEqual(lib.providerActions(env()), ["test", "edit"]);
    assert.equal(lib.canReset(env()), false);
    assert.equal(lib.canReset(env({ lane_override: "parallel" })), true);
    assert.equal(lib.canReset(env({ label: "My Ollama" })), true);
    assert.equal(lib.canReset(env({ url_saved: true })), true);
    assert.equal(lib.canReset(provider({ lane_override: "parallel" })), false);
});

test("problemLines names the provider whose variable was ignored", () => {
    assert.deepEqual(lib.problemLines({ llamacpp: "bad", local: "worse" }), ["llamacpp: bad", "local: worse"]);
    assert.deepEqual(lib.problemLines({}), []);
});

const check = (key: string, state: "done" | "error", detail: string, ms: number | null) => ({
    key,
    label: key === "models" ? "model list" : key,
    state,
    detail,
    ms,
});

test("testLine: testing, not tested, reachable and failed", () => {
    const ok = (detail: string, version: string | null): lib.ProviderTest => ({
        ok: true,
        checks: [check("models", "done", detail, 12)],
        version,
        warnings: [],
    });

    assert.deepEqual(lib.testLine(null, true, "ollama"), { dot: true, tone: "text-fg", text: "testing…" });
    assert.deepEqual(lib.testLine(null, false, "ollama"), {
        dot: false,
        tone: "text-fg-muted",
        text: "not tested yet",
    });
    assert.equal(
        lib.testLine(ok("3 listed", "0.40.18"), false, "ollama").text,
        "reachable · 12 ms · ollama 0.40.18 · 3 models",
    );
    assert.equal(lib.testLine(ok("1 listed", "b12977"), false, "llama_cpp").text, "reachable · 12 ms · llama.cpp b12977 · 1 model");
    assert.equal(lib.testLine(ok("2 listed", null), false, "openai_compat").text, "reachable · 12 ms · 2 models");
    assert.deepEqual(
        lib.testLine(
            { ok: false, checks: [check("models", "error", "no models (HTTP 404)", 9)], version: null, warnings: [] },
            false,
            "openai_compat",
        ),
        { dot: false, tone: "text-warn", text: "model list · no models (HTTP 404)" },
    );
});

test("suggestId and newForm pick a free id for the kind", () => {
    assert.equal(lib.suggestId("ollama", []), "local");
    assert.equal(lib.suggestId("llama_cpp", ["local"]), "llamacpp");
    assert.equal(lib.suggestId("openai_compat", ["openai"]), "openai2");
    assert.equal(lib.suggestId("openai_compat", ["openai", "openai2"]), "openai3");
    assert.deepEqual(lib.newForm("openai_compat", ["openai"]), {
        id: "openai2",
        kind: "openai_compat",
        label: "",
        base_url: "",
        api_key: "",
        lane: "",
        price_in: "",
        price_out: "",
    });
});

const form = (fields: Partial<lib.ProviderForm> = {}): lib.ProviderForm => ({
    id: " openai ",
    kind: "openai_compat",
    label: "  ",
    base_url: " https://api.openai.com/v1 ",
    api_key: " sk-1 ",
    lane: "",
    price_in: "0,4",
    price_out: "1.6",
    ...fields,
});

test("createBody trims, leaves out the empty and reads prices with a comma", () => {
    assert.deepEqual(lib.createBody(form()), {
        id: "openai",
        kind: "openai_compat",
        base_url: "https://api.openai.com/v1",
        key: "sk-1",
        price_in: 0.4,
        price_out: 1.6,
    });
    assert.deepEqual(
        lib.createBody(form({ label: "OpenAI", lane: "parallel", api_key: "", price_in: "", price_out: "" })),
        {
            id: "openai",
            kind: "openai_compat",
            base_url: "https://api.openai.com/v1",
            label: "OpenAI",
            lane: "parallel",
        },
    );
});

test("createBody rejects a form the server would reject", () => {
    const fails = (changes: Partial<lib.ProviderForm>, message: string) =>
        assert.throws(
            () => lib.createBody(form(changes)),
            (e: unknown) => e instanceof lib.ProviderFormError && e.message === message,
        );

    fails({ id: "Bad Id" }, "id: lowercase letters, digits and _, starting with a letter, up to 32 characters.");
    fails({ base_url: "  " }, "enter the base url.");
    fails({ label: "x".repeat(81) }, "name: up to 80 characters.");
    fails({ price_in: "x" }, "price in must be a number from 0 to 10000.");
    fails({ price_out: "-1" }, "price out must be a number from 0 to 10000.");
    fails({ price_out: "" }, "set both prices or neither.");
});

test("editBody sends only what changed", () => {
    const vllm = provider();

    assert.deepEqual(lib.editBody(lib.providerFormOf(vllm), vllm), {});
    assert.deepEqual(
        lib.editBody({ ...lib.providerFormOf(vllm), base_url: "http://localhost:9000/v1", api_key: " k " }, vllm),
        { base_url: "http://localhost:9000/v1", key: "k" },
    );
    assert.deepEqual(lib.editBody({ ...lib.providerFormOf(vllm), label: "vLLM" }, vllm), { label: "vLLM" });
    assert.deepEqual(lib.editBody({ ...lib.providerFormOf(vllm), label: "" }, provider({ label: "vLLM" })), {
        label: null,
    });
    assert.deepEqual(lib.editBody({ ...lib.providerFormOf(vllm), lane: "parallel" }, vllm), { lane: "parallel" });
    const chosen = provider({ lane_override: "parallel" });
    assert.deepEqual(lib.editBody({ ...lib.providerFormOf(chosen), lane: "" }, chosen), { lane: null });
});

test("editBody: prices change together and can be cleared", () => {
    const priced = provider({ price_in: 0.4, price_out: 1.6 });

    assert.deepEqual(lib.editBody({ ...lib.providerFormOf(provider()), price_in: "1", price_out: "2" }, provider()), {
        price_in: 1,
        price_out: 2,
    });
    assert.deepEqual(lib.editBody({ ...lib.providerFormOf(priced), price_in: "", price_out: "" }, priced), {
        price_in: null,
        price_out: null,
    });
    assert.throws(
        () => lib.editBody({ ...lib.providerFormOf(priced), price_out: "" }, priced),
        (e: unknown) => e instanceof lib.ProviderFormError && e.message === "set both prices or neither.",
    );
    assert.throws(
        () => lib.editBody({ ...lib.providerFormOf(provider()), base_url: " " }, provider()),
        (e: unknown) => e instanceof lib.ProviderFormError && e.message === "enter the base url.",
    );
});

test("editBody of a provider of the environment: an empty URL returns to the environment, there are no prices", () => {
    const local = env();
    const moved = env({ url_saved: true, base_url: "http://gpu-box:11434" });

    assert.deepEqual(lib.editBody(lib.providerFormOf(local), local), {});
    assert.deepEqual(lib.editBody({ ...lib.providerFormOf(local), base_url: "http://gpu-box:11434" }, local), {
        base_url: "http://gpu-box:11434",
    });
    assert.deepEqual(lib.editBody({ ...lib.providerFormOf(moved), base_url: "" }, moved), { base_url: null });
    assert.deepEqual(lib.editBody({ ...lib.providerFormOf(local), base_url: "" }, local), {});
    assert.deepEqual(lib.editBody({ ...lib.providerFormOf(local), label: "My Ollama" }, local), { label: "My Ollama" });
    assert.deepEqual(lib.editBody({ ...lib.providerFormOf(local), price_in: "1", price_out: "2" }, local), {});
});

test("providerStatus: an unconfirmed destination comes before the test", () => {
    const unconfirmed = lib.providerStatus(provider({ confirmed: false }), null, false);

    assert.equal(unconfirmed.action, "confirm");
    assert.equal(unconfirmed.tone, "text-warn");
    assert.ok(unconfirmed.text.startsWith("destination not confirmed"));
    assert.deepEqual(lib.providerStatus(provider(), null, false), {
        dot: false,
        tone: "text-fg-muted",
        text: "not tested yet",
        action: "",
    });
    assert.equal(lib.providerStatus(provider(), null, true).text, "testing…");
});

test("the lane options start with the automatic one, which sends nothing", () => {
    assert.deepEqual(
        lib.LANE_OPTIONS.map((option) => option.value),
        ["", "exclusive", "parallel"],
    );
});

test("pickDefaultModel prefers a model that runs here, namesByHand is for apis, modelLabel tags the cloud", () => {
    const models = [
        { name: "gpt-oss:120b-cloud", cloud: true },
        { name: "llama3:8b", cloud: false },
    ];

    assert.equal(lib.pickDefaultModel(models), "llama3:8b");
    assert.equal(lib.pickDefaultModel([models[0]]), "gpt-oss:120b-cloud");
    assert.equal(lib.pickDefaultModel([]), "");
    assert.equal(lib.namesByHand(provider()), true);
    assert.equal(lib.namesByHand(env()), false);
    assert.equal(lib.modelLabel((name) => name.toUpperCase(), models[0]), "GPT-OSS:120B-CLOUD · cloud");
    assert.equal(lib.modelLabel((name) => name, models[1]), "llama3:8b");
});

test("providerMeta shows secrets_dir source and secret_error", () => {
    const fromDir = provider({
        key: { source: "secrets_dir", last4: "5678", env: "LMAO_SECRET_VLLM", secret_error: null },
    });
    assert.match(lib.providerMeta(fromDir), /key from LMAO_SECRETS_DIR ••••5678/);

    const broken = provider({
        key: {
            source: "secrets_dir",
            last4: "",
            env: "LMAO_SECRET_VLLM",
            secret_error: "LMAO_SECRET_VLLM is empty or contains invalid characters",
        },
    });
    assert.match(
        lib.providerMeta(broken),
        /key error: LMAO_SECRET_VLLM is empty or contains invalid characters/,
    );
});
