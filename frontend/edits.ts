// The edits of a saved run in the UI. Pure; tested in tests/js/edits.test.ts.

import type { ApiResults } from "../types/results.js";
import { shortName } from "./names.ts";
import type { ModelEntry } from "./providers.ts";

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
