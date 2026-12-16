// The edits of a saved run in the UI. Pure; tested in tests/js/edits.test.ts.

import type { ApiResults } from "../types/results.js";
import { shortName } from "./names.ts";
import type { ModelEntry } from "./providers.ts";

export type GradeMode = "regrade_all" | "grade_remaining";

export interface GradeModeOption {
    value: GradeMode;
    label: string;
    hint: string;
}

export const GRADE_MODES: GradeModeOption[] = [
    {
        value: "regrade_all",
        label: "regrade all",
        hint: "every grade is made again by the new judge, and so is every reference that was not provided. the answers are kept.",
    },
    {
        value: "grade_remaining",
        label: "grade remaining",
        hint: "the grades that were made stay. the new judge grades only what failed or was never graded, and writes the references that could not be written: the run then has more than one judge.",
    },
];

export interface CandidateRow {
    id: string;
    label: string;
    short: string;
}

// The candidates of a run with their ids, in order.
export function candidateRows(
    data: Pick<ApiResults, "candidates" | "candidate_ids"> | null,
    display: (model: string) => string = shortName,
): CandidateRow[] {
    if (!data) return [];
    const rows: CandidateRow[] = [];
    data.candidates.forEach((label, index) => {
        const id = data.candidate_ids[index];
        if (id) rows.push({ id, label, short: display(label) });
    });
    return rows;
}

// The provider the candidates ran on, read from the first answer; "" when
// nothing was answered yet.
export function candidateProviderOf(data: Pick<ApiResults, "questions_results"> | null): string {
    for (const question of data?.questions_results ?? []) {
        for (const entry of question.results) return entry.provider;
    }
    return "";
}

// The models that are not candidates yet.
export function addableModels(models: ModelEntry[], present: readonly string[]): ModelEntry[] {
    const taken = new Set(present);
    return models.filter((model) => !taken.has(model.name));
}
