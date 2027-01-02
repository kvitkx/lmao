// Providers as /api/providers sends them, and the pure helpers of the provider
// screens: badges, confirmations, the forms of a provider. Tested in tests/js/providers.test.ts.

import type { Exposure, ProviderKind } from "../types/results.js";
import type { PreflightCheck } from "./remote.ts";

type Lane = "exclusive" | "parallel";
export type ConfirmWhat = "url" | "cloud";
export type Tone = "muted" | "fg" | "warn";

export type SecretSource = "env" | "secrets_dir" | "file" | null;

interface ProviderKey {
    source: SecretSource;
    last4: string;
    env: string; // the variable that can hold the key
    secret_error?: string | null;
}

// One provider of the registry. There is no key in it.
export interface Provider {
    id: string;
    kind: ProviderKind;
    label: string;
    base_url: string;
    source: "env" | "user";
    locked: boolean; // comes from the environment: it cannot be removed
    exposure: Exposure;
    private: boolean; // on this machine or on a private network
    lane: Lane; // the effective lane
    group: string | null;
    lane_override: Lane | null; // the lane the user chose
    url_saved: boolean; // a provider of the environment with a URL of the user
    confirmed: boolean;
    cloud_confirmed: boolean | null; // null: this kind has no cloud models
    key: ProviderKey;
    price_in: number | null;
    price_out: number | null;
    can: { list: boolean; load: boolean; unload: boolean; meter: boolean };
}

export interface KindInfo {
    name: ProviderKind;
    single: boolean;
    connected: boolean;
    addable: boolean;
}

// Reply of GET /api/providers.
export interface ProvidersReply {
    providers: Provider[];
    kinds: KindInfo[];
    problems: Record<string, string>; // provider id -> why its variable was ignored
}

// An entry of GET /api/providers/<id>/models.
export interface ModelEntry {
    name: string;
    cloud: boolean;
}

export const KIND_LABELS: Record<ProviderKind, string> = {
    ollama: "ollama",
    llama_cpp: "llama.cpp",
    openai_compat: "openai-compatible",
};

const CLOUD_URL = "https://ollama.com";

// --- tags --------------------------------------------------------------------

type Hosting = "local" | "internet";

// Where the models come from, whatever lane the provider runs in.
export function hostingOf(provider: Pick<Provider, "private">): Hosting {
    return provider.private ? "local" : "internet";
}

function hostnameOf(url: string): string {
    try {
        return new URL(url).hostname;
    } catch {
        return "";
    }
}

// A provider of the environment is `compose` when its URL is the name of a
// service of the Compose network, `env` otherwise. A URL of the user is neither.
export function originOf(provider: Provider): "compose" | "env" | null {
    if (provider.source !== "env" || provider.url_saved) return null;
    const service = provider.exposure === "host" && !hostnameOf(provider.base_url).includes(".");
    return service ? "compose" : "env";
}

export interface Badge {
    text: string;
    tone: Tone;
}

export function providerBadges(provider: Provider): Badge[] {
    const badges: Badge[] = [{ text: KIND_LABELS[provider.kind], tone: "muted" }];
    const origin = originOf(provider);
    if (origin) badges.push({ text: origin, tone: "muted" });
    badges.push({ text: hostingOf(provider), tone: "muted" });
    badges.push({ text: provider.lane, tone: provider.lane_override ? "fg" : "muted" });
    if (!provider.confirmed) badges.push({ text: "unconfirmed", tone: "warn" });
    return badges;
}

// A cloud model runs elsewhere whatever its provider says; a local one needs no tag.
export function modelBadges(provider: Provider, model: ModelEntry): Badge[] {
    if (!model.cloud) return [];
    const badges: Badge[] = [
        { text: "cloud", tone: "fg" },
        { text: "parallel", tone: "muted" },
    ];
    if (provider.cloud_confirmed === false) badges.push({ text: "unconfirmed", tone: "warn" });
    return badges;
}

// --- what is shown -------------------------------------------------------------

type PickerMode = "none" | "single" | "several";

// None: connect a runtime. One: no picker. Several: a picker of those connected.
export function pickerMode(providers: Provider[]): PickerMode {
    if (providers.length === 0) return "none";
    return providers.length === 1 ? "single" : "several";
}

// Only the kinds that can still be connected are offered.
export function addableKinds(kinds: KindInfo[]): ProviderKind[] {
    return kinds.filter((kind) => kind.addable).map((kind) => kind.name);
}

function keyText(provider: Provider): string {
    const { source, last4, env, secret_error } = provider.key;
    if (secret_error) return `key error: ${secret_error}`;
    if (source === "env") return `key from ${env}`;
    if (source === "secrets_dir") {
        return last4 ? `key from LMAO_SECRETS_DIR ••••${last4}` : "key from LMAO_SECRETS_DIR";
    }
    if (source === "file") return last4 ? `key ••••${last4}` : "key saved";
    return provider.kind === "ollama" ? "" : "no key";
}

function priceText(provider: Provider): string {
    if (provider.price_in === null || provider.price_out === null) return "";
    return `$${provider.price_in} in · $${provider.price_out} out per 1M tokens`;
}

// The line under the name of a provider.
export function providerMeta(provider: Provider): string {
    let origin = "";
    if (provider.source === "env") origin = provider.url_saved ? "saved url" : "from the environment";
    return [provider.base_url, origin, keyText(provider), priceText(provider)]
        .filter(Boolean)
        .join(" · ");
}

// Every provider can be tested and edited; only one of the user can be removed.
export function providerActions(provider: Provider): string[] {
    return ["test", "edit", ...(provider.locked ? [] : ["remove"])];
}

// What a provider of the environment keeps apart from it.
export function canReset(provider: Provider): boolean {
    return (
        provider.locked &&
        (provider.url_saved || provider.label !== provider.id || provider.lane_override !== null)
    );
}

export function problemLines(problems: Record<string, string>): string[] {
    return Object.entries(problems)
        .sort(([a], [b]) => a.localeCompare(b))
        .map(([id, text]) => `${id}: ${text}`);
}

// --- the test of a provider -----------------------------------------------------

// Reply of POST /api/providers/<id>/test.
export interface ProviderTest {
    ok: boolean;
    checks: PreflightCheck[];
    version: string | null;
    warnings: string[];
}

interface StatusLine {
    dot: boolean;
    tone: string;
    text: string;
}

function versionText(kind: ProviderKind, version: string): string {
    if (kind === "ollama") return `ollama ${version}`;
    return kind === "llama_cpp" ? `llama.cpp ${version}` : version;
}

export function testLine(report: ProviderTest | null, busy: boolean, kind: ProviderKind): StatusLine {
    if (busy) return { dot: true, tone: "text-fg", text: "testing…" };
    if (!report) return { dot: false, tone: "text-fg-muted", text: "not tested yet" };
    if (report.ok) {
        const models = report.checks.find((check) => check.key === "models");
        const count = /^(\d+) listed/.exec(models?.detail ?? "")?.[1];
        const parts = ["reachable"];
        if (models?.ms != null) parts.push(`${models.ms} ms`);
        if (report.version) parts.push(versionText(kind, report.version));
        if (count) parts.push(`${count} model${count === "1" ? "" : "s"}`);
        return { dot: true, tone: "text-fg", text: parts.join(" · ") };
    }
    const failed = report.checks.find((check) => check.state === "error");
    const text = failed ? `${failed.label} · ${failed.detail}` : "the test failed";
    return { dot: false, tone: "text-warn", text };
}

// --- confirmations -------------------------------------------------------------

export interface ProviderStatus extends StatusLine {
    action: "" | "confirm";
}

// The line under a provider: a destination nobody confirmed comes before the test.
export function providerStatus(
    provider: Provider,
    report: ProviderTest | null,
    busy: boolean,
): ProviderStatus {
    if (!provider.confirmed) {
        return {
            dot: false,
            tone: "text-warn",
            text: "destination not confirmed: nothing is sent there until you confirm",
            action: "confirm",
        };
    }
    return { ...testLine(report, busy, provider.kind), action: "" };
}

export const LANE_OPTIONS: { value: "" | Lane; label: string }[] = [
    { value: "", label: "automatic" },
    { value: "exclusive", label: "exclusive" },
    { value: "parallel", label: "parallel" },
];

export const LANE_HINT =
    "automatic: a provider on this machine or a private network shares its hardware with the models of the run, one model at a time; an api runs in parallel. exclusive and parallel overrule that.";

// What has to be confirmed before a call may go out (409 confirmation_required).
export interface Confirmation {
    provider: string;
    what: ConfirmWhat;
    url: string;
}

export function parseConfirmation(status: number, body: unknown): Confirmation | null {
    if (status !== 409 || typeof body !== "object" || body === null) return null;
    const reply = body as Record<string, unknown>;
    if (reply.code !== "confirmation_required") return null;
    return {
        provider: String(reply.provider ?? ""),
        what: reply.what === "cloud" ? "cloud" : "url",
        url: String(reply.url ?? ""),
    };
}

// The same question, asked before the server is: the view of the provider knows.
export function pendingConfirmation(provider: Provider, model: ModelEntry | null): Confirmation | null {
    if (!provider.confirmed) {
        return { provider: provider.id, what: "url", url: provider.base_url };
    }
    if (model?.cloud && provider.cloud_confirmed === false) {
        return { provider: provider.id, what: "cloud", url: CLOUD_URL };
    }
    return null;
}

export interface Notice {
    title: string;
    lines: string[];
    button: string;
}

export function confirmNotice(confirmation: Confirmation, label: string, model: string | null): Notice {
    if (confirmation.what === "cloud") {
        return {
            title: model ? `${model} runs in the ollama cloud` : "cloud models run in the ollama cloud",
            lines: [
                `prompts and answers leave this machine through ${confirmation.url}, although this ollama is local.`,
            ],
            button: "confirm cloud route",
        };
    }
    return {
        title: `confirm where ${label} sends its calls`,
        lines: [
            confirmation.url,
            "questions, criteria, reference answers and candidate answers are sent there. the key is bound to this address.",
        ],
        button: "confirm destination",
    };
}

// --- the form of a provider ----------------------------------------------------

export interface ProviderForm {
    id: string;
    kind: ProviderKind;
    label: string;
    base_url: string;
    api_key: string; // never filled from a provider
    lane: "" | Lane; // empty: the kind and the address decide
    price_in: string;
    price_out: string;
}

// The body of POST /api/providers and PATCH /api/providers/<id>. A null drops
// what a provider of the environment keeps apart from it.
export interface ProviderBody {
    id?: string;
    kind?: ProviderKind;
    label?: string | null;
    base_url?: string | null;
    key?: string;
    lane?: Lane | null;
    price_in?: number | null;
    price_out?: number | null;
}

// A form the UI cannot send: the message is shown to the user as is.
export class ProviderFormError extends Error {}

const ID_RE = /^[a-z][a-z0-9_]{0,31}$/;
const MAX_LABEL = 80;
const MAX_PRICE = 10_000;

export const BASE_URL_EXAMPLES: Record<ProviderKind, string> = {
    ollama: "http://localhost:11434",
    llama_cpp: "http://localhost:8080",
    openai_compat: "https://api.openai.com/v1",
};

const BASE_IDS: Record<ProviderKind, string> = {
    ollama: "local",
    llama_cpp: "llamacpp",
    openai_compat: "openai",
};

export function suggestId(kind: ProviderKind, taken: string[]): string {
    const base = BASE_IDS[kind];
    if (!taken.includes(base)) return base;
    for (let n = 2; ; n += 1) {
        const id = `${base}${n}`;
        if (!taken.includes(id)) return id;
    }
}

export function newForm(kind: ProviderKind, taken: string[]): ProviderForm {
    return {
        id: suggestId(kind, taken),
        kind,
        label: "",
        base_url: "",
        api_key: "",
        lane: "",
        price_in: "",
        price_out: "",
    };
}

export function providerFormOf(provider: Provider): ProviderForm {
    const price = (value: number | null) => (value === null ? "" : String(value));
    return {
        id: provider.id,
        kind: provider.kind,
        label: provider.label,
        base_url: provider.base_url,
        api_key: "",
        lane: provider.lane_override ?? "",
        price_in: price(provider.price_in),
        price_out: price(provider.price_out),
    };
}

function parsePrice(text: string, name: string): number | null {
    const clean = text.trim().replace(",", ".");
    if (!clean) return null;
    const value = Number(clean);
    if (!Number.isFinite(value) || value < 0 || value > MAX_PRICE) {
        throw new ProviderFormError(`${name} must be a number from 0 to ${MAX_PRICE}.`);
    }
    return value;
}

function parsePrices(form: ProviderForm): [number | null, number | null] {
    const low = parsePrice(form.price_in, "price in");
    const high = parsePrice(form.price_out, "price out");
    if ((low === null) !== (high === null)) {
        throw new ProviderFormError("set both prices or neither.");
    }
    return [low, high];
}

function checkLabel(label: string): void {
    if (label.length > MAX_LABEL) {
        throw new ProviderFormError(`name: up to ${MAX_LABEL} characters.`);
    }
}

export function createBody(form: ProviderForm): ProviderBody {
    const id = form.id.trim();
    if (!ID_RE.test(id)) {
        throw new ProviderFormError(
            "id: lowercase letters, digits and _, starting with a letter, up to 32 characters.",
        );
    }
    const baseUrl = form.base_url.trim();
    if (!baseUrl) throw new ProviderFormError("enter the base url.");
    const body: ProviderBody = { id, kind: form.kind, base_url: baseUrl };
    const label = form.label.trim();
    if (label) {
        checkLabel(label);
        body.label = label;
    }
    if (form.lane) body.lane = form.lane;
    const key = form.api_key.trim();
    if (key) body.key = key;
    const [low, high] = parsePrices(form);
    if (low !== null && high !== null) {
        body.price_in = low;
        body.price_out = high;
    }
    return body;
}

// Only what differs from the provider is sent. For a provider of the
// environment an empty URL returns to the environment's, and it has no prices.
export function editBody(form: ProviderForm, provider: Provider): ProviderBody {
    const body: ProviderBody = {};

    const url = form.base_url.trim();
    if (provider.locked && url === "") {
        if (provider.url_saved) body.base_url = null;
    } else {
        if (!url) throw new ProviderFormError("enter the base url.");
        if (url !== provider.base_url) body.base_url = url;
    }

    const label = form.label.trim();
    checkLabel(label);
    if ((label || provider.id) !== provider.label) body.label = label || null;

    const lane = form.lane || null;
    if (lane !== provider.lane_override) body.lane = lane;

    const key = form.api_key.trim();
    if (key) body.key = key;

    if (!provider.locked) {
        const [low, high] = parsePrices(form);
        if (low !== provider.price_in || high !== provider.price_out) {
            body.price_in = low;
            body.price_out = high;
        }
    }
    return body;
}

// --- models ------------------------------------------------------------------

// The judge of an api is named by hand: its list is only a suggestion. The
// models of ollama and llama.cpp are files of the server: they are chosen.
export function namesByHand(provider: Pick<Provider, "kind">): boolean {
    return provider.kind === "openai_compat";
}

// The first model that runs here, else the first one: a cloud model is never
// picked for the user, because it needs a confirmation.
export function pickDefaultModel(models: ModelEntry[]): string {
    return (models.find((model) => !model.cloud) ?? models[0])?.name ?? "";
}

export function modelLabel(display: (name: string) => string, model: ModelEntry): string {
    return model.cloud ? `${display(model.name)} · cloud` : display(model.name);
}

// The one thing the setup panel says about a route: how its calls are run.
export function modeLabel(provider: Provider | null, cloud: boolean): string {
    if (!provider) return "";
    const mode = cloud || provider.lane !== "exclusive" ? "parallel" : "exclusive · one at a time";
    return provider.confirmed ? mode : `${mode} · unconfirmed`;
}
