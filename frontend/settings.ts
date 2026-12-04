// The settings screen: server-level values. Pure; tested in tests/js/settings.test.ts.

import { parseNumber, type RegistryEntry } from "./params.ts";
import type { ConnectionStatus } from "./remote.ts";

// Reply of GET /api/settings.
export interface ServerSettings {
    ollama: {
        base_url: string; // the one in use
        saved: string | null;
        env: string; // name of the environment variable
        env_value: string | null;
        default: string;
    };
    execution: { timeout_s: number | null; workers: number | null };
    registry: RegistryEntry[];
}

export interface SettingsForm {
    ollama_base_url: string;
    timeout_s: string;
    workers: string;
}

// The body of PUT /api/settings: null clears a value.
export interface SettingsBody {
    ollama_base_url: string | null;
    timeout_s: number | null;
    workers: number | null;
}

// A form the UI cannot send: the message is shown to the user as is.
export class SettingsFormError extends Error {}

const text = (value: number | string | null | undefined) => (value == null ? "" : String(value));

// An empty field means "not set": the value in use comes from the environment
// or the default, which the placeholder shows.
export function settingsForm(settings: ServerSettings | null): SettingsForm {
    return {
        ollama_base_url: text(settings?.ollama.saved),
        timeout_s: text(settings?.execution.timeout_s),
        workers: text(settings?.execution.workers),
    };
}

// The server-level numbers of the registry (call timeout, cloud workers).
export function limitFields(registry: RegistryEntry[]): RegistryEntry[] {
    return registry.filter((entry) => entry.level === "server");
}

export function settingsBody(form: SettingsForm, registry: RegistryEntry[]): SettingsBody {
    const number = (key: "timeout_s" | "workers"): number | null => {
        const entry = limitFields(registry).find((e) => e.key === key);
        const raw = form[key].trim();
        if (!raw || !entry) return null;
        const parsed = parseNumber(entry, raw);
        if ("error" in parsed) throw new SettingsFormError(parsed.error);
        return parsed.value;
    };
    return {
        ollama_base_url: form.ollama_base_url.trim() || null,
        timeout_s: number("timeout_s"),
        workers: number("workers"),
    };
}

// What the empty base url field falls back to.
export function ollamaPlaceholder(settings: ServerSettings | null): string {
    return settings?.ollama.env_value || settings?.ollama.default || "";
}

export function ollamaHint(settings: ServerSettings | null): string {
    if (!settings) return "";
    const { env, env_value, default: fallback } = settings.ollama;
    const from = env_value ? `${env} (${env_value})` : `${env}, not set`;
    return `empty = ${from} · default ${fallback}`;
}

// Reply of POST /api/settings/test.
export interface SettingsTest {
    ok: boolean;
    ms: number;
    version: string | null;
    models: number;
    url: string;
}

// The line under the buttons: the result of the last test.
export function settingsStatus(report: SettingsTest | null, busy: boolean): ConnectionStatus {
    if (busy) return { dot: true, tone: "text-fg", text: "testing…" };
    if (!report) return { dot: false, tone: "text-fg-muted", text: "not tested yet" };
    if (!report.ok) {
        return {
            dot: false,
            tone: "text-warn",
            text: `${report.url} does not answer: is ollama running?`,
        };
    }
    const n = report.models;
    const parts = ["reachable", `${report.ms} ms`];
    if (report.version) parts.push(`ollama ${report.version}`);
    parts.push(`${n} model${n === 1 ? "" : "s"}`);
    return { dot: true, tone: "text-fg", text: parts.join(" · ") };
}
