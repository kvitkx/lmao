// The settings screen: server-level values. Pure; tested in tests/js/settings.test.ts.
// The providers have their own module (providers.ts).

import { parseNumber, type RegistryEntry } from "./params.ts";

// Reply of GET /api/settings.
export interface ServerSettings {
    execution: { timeout_s: number | null; workers: number | null };
    registry: RegistryEntry[];
}

export interface SettingsForm {
    timeout_s: string;
    workers: string;
}

// The body of PUT /api/settings: null clears a value.
export interface SettingsBody {
    timeout_s: number | null;
    workers: number | null;
}

// A form the UI cannot send: the message is shown to the user as is.
export class SettingsFormError extends Error {}

const text = (value: number | string | null | undefined) => (value == null ? "" : String(value));

// An empty field means "not set": the default applies, which the placeholder shows.
export function settingsForm(settings: ServerSettings | null): SettingsForm {
    return {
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
    return { timeout_s: number("timeout_s"), workers: number("workers") };
}
