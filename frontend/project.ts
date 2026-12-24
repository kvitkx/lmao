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

// Reply of POST /api/project/import: the setup form, in the shape of the
// /api/evaluate payload, and how the providers of the file stand.
export interface ImportedProject {
    judge_provider?: string;
    judge?: string;
    candidate_provider?: string;
    candidates?: string[];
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
    selected: string[]; // the candidates of the file that the provider has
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
    const judgeId = project.judge_provider;
    if (judgeId !== undefined && project.judge !== undefined) {
        if (usable(judgeId)) {
            judgeProvider = judgeId;
            const list = lists[judgeId];
            const host = byId.get(judgeId) as Provider;
            if (namesByHand(host) || list === undefined || list.some((m) => m.name === project.judge)) {
                judge = project.judge;
            } else {
                notes.push(`judge ${project.judge} is not installed`);
            }
        } else {
            notes.push(unusable(judgeId, project.provider_issues[judgeId]));
        }
    }

    let candidateProvider: string | null = null;
    let selected: string[] = [];
    const candidateId = project.candidate_provider;
    const candidates = project.candidates ?? [];
    if (candidateId !== undefined && candidates.length > 0) {
        if (usable(candidateId)) {
            candidateProvider = candidateId;
            const list = lists[candidateId];
            if (list === undefined) {
                selected = [...candidates];
            } else {
                const installed = new Set(list.map((m) => m.name));
                const missing: string[] = [];
                for (const name of candidates) {
                    if (installed.has(name)) {
                        selected.push(name);
                    } else {
                        missing.push(name);
                    }
                }
                if (missing.length) notes.push(`not installed: ${missing.join(", ")}`);
            }
        } else if (candidateId !== judgeId) {
            notes.push(unusable(candidateId, project.provider_issues[candidateId]));
        }
    }

    return { judgeProvider, judge, candidateProvider, selected, notes };
}
