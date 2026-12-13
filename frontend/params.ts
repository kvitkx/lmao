// The parameters of one run, generated from the settings registry that
// GET /api/settings returns. Pure; tested in tests/js/params.test.ts.

import type { ProviderKind } from "../types/results.js";

export type ParamType = "int" | "float" | "bool";
export type ParamValue = number | boolean;

// One entry of core/settings.py, as the API sends it.
export interface RegistryEntry {
    scope: string;
    key: string;
    type: ParamType;
    default: ParamValue | null;
    bounds: [number | null, number | null] | null;
    label: string;
    description: string;
    level: "run" | "server";
}

export interface ParamField extends RegistryEntry {
    id: string; // scope.key, the key of the form value
    name: string; // the label as the UI writes it
    placeholder: string;
}

type PayloadKey = "candidate_params" | "judge_params" | "scoring" | "execution";

export interface ParamGroup {
    scope: string;
    title: string;
    payloadKey: PayloadKey;
    fields: ParamField[];
}

const GROUPS: { scope: string; title: string; payloadKey: PayloadKey }[] = [
    { scope: "candidate", title: "candidates", payloadKey: "candidate_params" },
    { scope: "judge", title: "judge", payloadKey: "judge_params" },
    { scope: "scoring", title: "scoring", payloadKey: "scoring" },
    { scope: "execution", title: "execution", payloadKey: "execution" },
];

// The fields of a run: every registry entry that is not a server-level value.
export function paramGroups(registry: RegistryEntry[]): ParamGroup[] {
    return GROUPS.map((group) => ({
        ...group,
        fields: registry
            .filter((entry) => entry.level === "run" && entry.scope === group.scope)
            .map(
                (entry): ParamField => ({
                    ...entry,
                    id: `${entry.scope}.${entry.key}`,
                    name: entry.label.toLowerCase(),
                    placeholder: entry.default === null ? "default" : String(entry.default),
                }),
            ),
    })).filter((group) => group.fields.length > 0);
}

// The kinds of the providers a run uses, for the parameters of each scope.
export interface ScopeKinds {
    candidate: ProviderKind | null;
    judge: ProviderKind | null;
}

// A parameter that the server of a kind does not take from a request: llama.cpp
// fixes the context window when it starts (--ctx-size).
export function launchOnly(field: Pick<ParamField, "scope" | "key">, kinds: ScopeKinds): boolean {
    if (field.key !== "context_length") return false;
    if (field.scope === "candidate") return kinds.candidate === "llama_cpp";
    return field.scope === "judge" && kinds.judge === "llama_cpp";
}

export function launchOnlyIds(groups: ParamGroup[], kinds: ScopeKinds): Set<string> {
    const ids = new Set<string>();
    for (const group of groups) {
        for (const field of group.fields) if (launchOnly(field, kinds)) ids.add(field.id);
    }
    return ids;
}

// What the form holds: the text of a number, or the state of a switch.
export type ParamValues = Record<string, string | boolean>;

export function emptyValues(groups: ParamGroup[]): ParamValues {
    const values: ParamValues = {};
    for (const group of groups) {
        for (const field of group.fields) {
            values[field.id] = field.type === "bool" ? field.default === true : "";
        }
    }
    return values;
}

// 'an integer from 1 to 100', 'a number, 0 or more'
function describe(entry: RegistryEntry): string {
    const [low, high] = entry.bounds ?? [null, null];
    const kind = entry.type === "int" ? "an integer" : "a number";
    if (low !== null && high !== null) return `${kind} from ${low} to ${high}`;
    if (low !== null) return `${kind}, ${low} or more`;
    return kind;
}

// The number in a text field, or the reason it is not acceptable.
export function parseNumber(
    entry: RegistryEntry,
    raw: string,
    name = entry.label.toLowerCase(),
): { value: number } | { error: string } {
    const text = raw.trim().replace(",", ".");
    const value = Number(text);
    const [low, high] = entry.bounds ?? [null, null];
    const valid =
        text !== "" &&
        Number.isFinite(value) &&
        (entry.type !== "int" || Number.isInteger(value)) &&
        (low === null || value >= low) &&
        (high === null || value <= high);
    return valid ? { value } : { error: `${name}: must be ${describe(entry)}.` };
}

export interface ParamsPayload {
    candidate_params?: Record<string, ParamValue>;
    judge_params?: Record<string, ParamValue>;
    scoring?: Record<string, ParamValue>;
    execution?: Record<string, ParamValue>;
}

export interface ParamsResult {
    payload: ParamsPayload; // only the values that differ from the default
    error: string | null; // the first field that is not acceptable
    changed: number;
}

// The payload of the form. A blank field, or a value equal to the default, is
// left out; a field that is not acceptable is left out too and named in `error`.
export function readParams(
    groups: ParamGroup[],
    values: ParamValues,
    skip: ReadonlySet<string> = new Set(),
): ParamsResult {
    const payload: ParamsPayload = {};
    let error: string | null = null;
    let changed = 0;

    for (const group of groups) {
        for (const field of group.fields) {
            if (skip.has(field.id)) continue;
            const raw = values[field.id];
            let value: ParamValue | null = null;

            if (field.type === "bool") {
                if (typeof raw === "boolean" && raw !== (field.default === true)) value = raw;
            } else if (typeof raw === "string" && raw.trim() !== "") {
                const parsed = parseNumber(field, raw);
                if ("error" in parsed) {
                    error ??= parsed.error;
                    continue;
                }
                if (parsed.value !== field.default) value = parsed.value;
            }

            if (value === null) continue;
            (payload[group.payloadKey] ??= {})[field.key] = value;
            changed += 1;
        }
    }
    return { payload, error, changed };
}

// The form values for the parameters of an imported project.
export function paramsFromForm(
    groups: ParamGroup[],
    form: Partial<Record<PayloadKey, Record<string, ParamValue>>>,
): ParamValues {
    const values = emptyValues(groups);
    for (const group of groups) {
        const given = form[group.payloadKey] ?? {};
        for (const field of group.fields) {
            if (!(field.key in given)) continue;
            const value = given[field.key];
            values[field.id] = field.type === "bool" ? Boolean(value) : String(value);
        }
    }
    return values;
}
