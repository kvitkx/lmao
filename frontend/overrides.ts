// Per-model parameter overrides of the setup form, keyed by model name.
// A blank field inherits the shared value, so a value equal to the registry
// default is still sent: the shared one may differ.

import { type ParamField, parseNumber } from "./params.ts";
import type { CandidateEntry } from "./project.ts";

export type Drafts = Record<string, Record<string, string>>;

export const draftsOf = (entry: CandidateEntry): Record<string, string> =>
    Object.fromEntries(Object.entries(entry.params ?? {}).map(([k, v]) => [k, String(v)]));

// The entries to send. Variants of one model (from a file) stay as they are.
export function overrideEntries(
    selected: readonly string[],
    imported: readonly CandidateEntry[],
    drafts: Drafts,
    fieldsOf: (model: string) => ParamField[],
): { entries: CandidateEntry[]; error: string | null } {
    let error: string | null = null;
    const entries = selected.flatMap((model): CandidateEntry[] => {
        const own = imported.filter((entry) => entry.model === model);
        if (own.length > 1) return own;
        const params: NonNullable<CandidateEntry["params"]> = {};
        for (const field of fieldsOf(model)) {
            const raw = drafts[model]?.[field.key]?.trim();
            if (!raw) continue;
            if (field.type === "bool") {
                params[field.key] = raw === "true";
                continue;
            }
            const parsed = parseNumber(field, raw);
            if ("error" in parsed) error ??= `${model}: ${parsed.error}`;
            else params[field.key] = parsed.value;
        }
        if (!own.length && !Object.keys(params).length) return [];
        return [{ ...own[0], model, params }];
    });
    return { entries, error };
}
