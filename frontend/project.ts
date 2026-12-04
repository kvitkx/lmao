// The project file in the UI: what an import brings into the setup form.
// Pure; tested in tests/js/project.test.ts. The file itself is read and
// written by the server (api/project_file.py).

import type { FormCase } from "./cases.ts";
import type { ParamValue } from "./params.ts";

export const PROJECT_MAX_BYTES = 2 * 1024 * 1024;
export const PROJECT_TOO_LARGE = "the file is too large (max 2 MB).";
export const PROJECT_FILE_NAME = "lmao-project.jsonl";

// A file the UI cannot import: the message is shown to the user as is.
export class ProjectFileError extends Error {}

export interface ImportedCase {
    id: string;
    tag: string;
    question: string;
    specific_rationale: string;
    reference: string;
}

// Reply of POST /api/project/import: the setup form, in the shape of the
// /api/evaluate payload.
export interface ImportedProject {
    judge: string;
    judge_provider: string;
    candidates: string[];
    base_rationale: string;
    test_cases: ImportedCase[];
    candidate_params: Record<string, ParamValue>;
    judge_params: Record<string, ParamValue>;
    scoring: Record<string, ParamValue>;
    execution: Record<string, ParamValue>;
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

export interface ImportPlan {
    judge: string | null; // the local judge to select, or null to leave it
    selected: string[]; // the installed candidates of the file
    notes: string[];
}

// What of a project the installed models can honour. `judgeChoices` are the
// models a judge of the file's provider can be; `connectionModel` is the model
// of the saved connection (the judge of an openai project).
export function planImport(
    project: ImportedProject,
    models: string[],
    judgeChoices: string[],
    connectionModel: string | null,
): ImportPlan {
    const notes = [...project.notes];
    let judge: string | null = null;

    if (project.judge_provider === "openai") {
        if (connectionModel !== null && connectionModel !== project.judge) {
            notes.push(
                `the judge model of the file is ${project.judge}, the saved connection uses ${connectionModel || "no model"}`,
            );
        }
    } else if (judgeChoices.includes(project.judge)) {
        judge = project.judge;
    } else {
        notes.push(`judge ${project.judge} is not installed`);
    }

    const installed = new Set(models);
    const selected = project.candidates.filter((model) => installed.has(model));
    const missing = project.candidates.filter((model) => !installed.has(model));
    if (missing.length) notes.push(`not installed: ${missing.join(", ")}`);

    return { judge, selected, notes };
}
