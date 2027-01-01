// The project file in the UI: what an import brings into the setup form.
// Pure; tested in tests/js/project.test.ts. The file itself is read and
// written by the server (api/project_file.py).

import type { FormCase } from "./cases.ts";
import type { ParamValue } from "./params.ts";
import { type ModelEntry, namesByHand, type Provider } from "./providers.ts";

export const PROJECT_MAX_BYTES = 2 * 1024 * 1024;
export const PROJECT_TOO_LARGE = "the file is too large (max 2 MB).";
export const PROJECT_FILE_NAME = "lmao-project.jsonl";

// A file the UI cannot import: the message is shown to the user as is.
export class ProjectFileError extends Error {}

interface ImportedCase {
    id: string;
    tag: string;
    question: string;
    specific_rationale: string;
    reference: string;
}

// How a provider of the file stands against the connected ones.
type ProviderIssue = "bound" | "conflict" | "missing";

// A candidate with its own provider and parameter overrides.
export interface CandidateEntry {
    id?: string;
    model: string;
    label?: string;
    provider?: string;
    params?: Record<string, ParamValue>;
}

// The `candidates` of a payload: plain names unless an import brought entries
// for them, which carry what the form cannot show.
export function payloadCandidates(
    selected: string[],
    entries: CandidateEntry[],
): string[] | CandidateEntry[] {
    if (!selected.some((name) => entries.some((e) => e.model === name))) return [...selected];
    // Two imports may reuse an id or a label: the server then makes a new one.
    const ids = new Set<string>();
    const labels = new Set<string>();
    const rows = selected.flatMap((name) => {
        const own = entries.filter((e) => e.model === name);
        return own.length ? own : [{ model: name }];
    });
    return rows.map(({ id, label, ...rest }: CandidateEntry) => {
        const row: CandidateEntry = { ...rest };
        if (id !== undefined && !ids.has(id)) ids.add((row.id = id));
        if (label !== undefined && !labels.has(label)) labels.add((row.label = label));
        return row;
    });
}

// Reply of POST /api/project/import: the setup form, in the shape of the
// /api/evaluate payload, and how the providers of the file stand.
export interface ImportedProject {
    judges?: { id: string; provider: string; model: string; params: Record<string, ParamValue> }[];
    reference_judge?: string | null;
    summary_judge?: string | null;
    candidate_provider?: string;
    candidates?: string[];
    candidate_entries?: CandidateEntry[];
    base_rationale?: string;
    test_cases?: ImportedCase[];
    candidate_params?: Record<string, ParamValue>;
    judge_params?: Record<string, ParamValue>;
    scoring?: Record<string, ParamValue>;
    execution?: Record<string, ParamValue>;
    present?: string[];
    complete?: boolean;
    provider_issues: Record<string, ProviderIssue>;
    notes: string[];
}

export function formCase(c: ImportedCase): Required<Omit<FormCase, "id" | "open">> {
    return {
        qid: c.id,
        tag: c.tag,
        question: c.question,
        rationale: c.specific_rationale,
        reference: c.reference,
    };
}

interface ImportPlan {
    judgeProvider: string | null; // the provider to select, or null to leave it
    judge: string | null; // the judge model to set; null: none of the file fits
    candidateProvider: string | null;
    selected: string[]; // the candidates of the file that their providers have
    entries: CandidateEntry[]; // the overrides of the selected candidates
    notes: string[];
}

function unusable(id: string, issue: ProviderIssue | undefined): string {
    return issue === "conflict"
        ? `provider ${id} of the file is another kind or at another address than the connected one`
        : `provider ${id} of the file is not connected`;
}

// What of a project the connected providers can honour. `lists` are the models
// already known by provider id; a provider without a list (not confirmed, not
// asked yet) keeps the names of the file, the server checks them at the run.
export function planImport(
    project: ImportedProject,
    providers: Provider[],
    lists: Record<string, ModelEntry[] | undefined>,
): ImportPlan {
    const notes = [...project.notes];
    const byId = new Map(providers.map((provider) => [provider.id, provider]));
    const usable = (id: string) => project.provider_issues[id] === "bound" && byId.has(id);

    let judgeProvider: string | null = null;
    let judge: string | null = null;
    const first = project.judges?.[0];
    const judgeId = first?.provider;
    if ((project.judges?.length ?? 0) > 1) {
        notes.push("the setup form takes one judge: the first one is used");
    }
    if (judgeId !== undefined && first !== undefined) {
        if (usable(judgeId)) {
            judgeProvider = judgeId;
            const list = lists[judgeId];
            const host = byId.get(judgeId) as Provider;
            if (namesByHand(host) || list === undefined || list.some((m) => m.name === first.model)) {
                judge = first.model;
            } else {
                notes.push(`judge ${first.model} is not installed`);
            }
        } else {
            notes.push(unusable(judgeId, project.provider_issues[judgeId]));
        }
    }

    let candidateProvider: string | null = null;
    let selected: string[] = [];
    let entries: CandidateEntry[] = [];
    const candidateId = project.candidate_provider;
    const all: CandidateEntry[] =
        project.candidate_entries ??
        (project.candidates ?? []).map((model) => ({ model, provider: candidateId }));
    if (candidateId !== undefined && all.length > 0) {
        const missing = new Set<string>();
        const unreachable = new Set<string>();
        const kept = all.filter((entry) => {
            const id = entry.provider ?? candidateId;
            if (!usable(id)) {
                unreachable.add(id);
                return false;
            }
            const list = lists[id];
            if (list === undefined || list.some((m) => m.name === entry.model)) return true;
            missing.add(entry.model);
            return false;
        });
        for (const id of unreachable) {
            if (id !== judgeId) notes.push(unusable(id, project.provider_issues[id]));
        }
        if (missing.size) notes.push(`not installed: ${[...missing].join(", ")}`);
        if (usable(candidateId) || kept.length) {
            candidateProvider = usable(candidateId) ? candidateId : (kept[0].provider as string);
            selected = [...new Set(kept.map((e) => e.model))];
            entries = project.candidate_entries ? kept : [];
            const elsewhere = entries.filter((e) => e.provider !== candidateProvider);
            if (elsewhere.length) {
                const names = elsewhere.map((e) => `${e.label ?? e.model} on ${e.provider}`);
                notes.push(`also in the run: ${names.join(", ")}`);
            }
        }
    }

    return { judgeProvider, judge, candidateProvider, selected, entries, notes };
}
