// The export tab: what is included, the format, the request and the preview.
// Pure; tested in tests/js/export.test.ts. The files are built by core/export.py.

export const FORMATS = ["json", "jsonl", "csv", "markdown", "sqlite", "pdf"] as const;
export type ExportFormat = (typeof FORMATS)[number];

export const EXTENSIONS: Record<ExportFormat, string> = {
    json: "json",
    jsonl: "jsonl",
    csv: "csv",
    markdown: "md",
    sqlite: "sqlite",
    pdf: "pdf",
};

export type Flag =
    | "judge"
    | "criteria"
    | "references"
    | "scoring"
    | "execution"
    | "run_meta"
    | "timings"
    | "answers"
    | "grades"
    | "summary"
    | "judge_summary";
type ListKey = "candidates" | "questions" | "parameters" | "extraModels";

const FLAGS: Flag[] = [
    "judge",
    "criteria",
    "references",
    "scoring",
    "execution",
    "run_meta",
    "timings",
    "answers",
    "grades",
    "summary",
    "judge_summary",
];
const LISTS: ListKey[] = ["candidates", "questions", "parameters", "extraModels"];

// What the form holds: a switch per section and the ids that are kept.
export interface Include extends Record<Flag, boolean> {
    candidates: string[];
    questions: string[];
    parameters: string[];
    extraModels: string[]; // models that are not candidates of the run
}

// What the run has to offer (`available` of the preview reply).
interface ParamInfo {
    name: string;
    value: number | boolean | null; // null: the model's own default
    used_by: string[];
}

interface RemovedCandidate {
    id: string;
    label: string;
    provider: string;
    model: string;
}

export interface Available {
    judge: { provider: string; model: string };
    candidates: { id: string; label: string; provider: string }[];
    removed_candidates: RemovedCandidate[];
    questions: { id: string; tag: string }[];
    references: { provided: number; generated: number };
    parameters: ParamInfo[];
    scoring: { pass_min_score: number };
    results: { answers: number; grades: number };
    criteria: boolean;
    execution: boolean;
}

export type PresetKey = "run_file" | "full" | "results" | "report";

export interface PresetSpec {
    format: ExportFormat;
    include: Partial<Record<Flag, boolean>> & { parameters?: string[] };
}

interface Check {
    runnable: boolean;
    importable: boolean;
    reason: string | null;
}

// Reply of POST /api/results/<id>/export/preview.
export interface Preview {
    format: ExportFormat;
    filename: string;
    bytes: number | null; // null for pdf: the preview does not render it
    preview: string | null; // the first lines; null for sqlite
    truncated: boolean;
    tables: Record<string, number> | null; // sqlite only
    counts: Record<string, number>;
    check: Check | null; // jsonl only
    omitted: string[];
    notes: string[];
    available: Available;
    presets: Record<PresetKey, PresetSpec>;
}

// The body of POST .../export and .../export/preview.
export type PdfTheme = "light" | "dark";

export interface ExportRequest {
    format: ExportFormat;
    include?: Partial<Record<Flag, boolean>> & {
        candidates?: string[];
        questions?: string[];
        parameters?: string[];
        extra_models?: string[];
    };
    theme?: PdfTheme;
}

export const PRESETS: { key: PresetKey; label: string; hint: string }[] = [
    { key: "run_file", label: "run file", hint: "the setup of the run, as jsonl: it can be run again" },
    { key: "full", label: "full", hint: "everything, as the sqlite file of the run" },
    { key: "results", label: "results", hint: "answers, grades and summary, as csv" },
    { key: "report", label: "report", hint: "visual pdf report: summary, charts, models and run info" },
];

export const FORMAT_HINTS: Record<ExportFormat, string> = {
    json: "versioned lmao.report/1 JSON report for scripts, CI and tools",
    jsonl: "records of a project file: runs again, and the setup import reads it",
    csv: "one row per answer; without answers, the summary or the setup",
    markdown: "a report to read: the setup, the summary and every answer",
    sqlite: "the whole run file, as the app keeps it",
    pdf: "a printable vector report: summary, charts, models and selected details",
};

export const PREVIEW_HINTS: Record<ExportFormat, string> = {
    json: "the JSON report document",
    jsonl: "the first records of the file",
    csv: "the first rows of the file",
    markdown: "the first lines of the file",
    sqlite: "the tables of the run file",
    pdf: "the sections of the PDF report",
};

// How many characters `show all` puts on the page.
export const VIEW_CHARS = 200_000;

// --- the selection ---------------------------------------------------------

export function setParameters(available: Available): string[] {
    return available.parameters.filter((p) => p.used_by.length > 0).map((p) => p.name);
}

// Everything the run has, and no model that is not in it.
export function allIncluded(available: Available): Include {
    return {
        judge: true,
        criteria: true,
        references: true,
        scoring: true,
        execution: true,
        run_meta: true,
        timings: true,
        answers: true,
        grades: true,
        summary: true,
        judge_summary: true,
        candidates: available.candidates.map((c) => c.id),
        questions: available.questions.map((q) => q.id),
        parameters: setParameters(available),
        extraModels: [],
    };
}

export function applyPreset(spec: PresetSpec, available: Available): Include {
    const { parameters, ...flags } = spec.include;
    const include: Include = { ...allIncluded(available), ...flags };
    if (parameters) include.parameters = include.parameters.filter((n) => parameters.includes(n));
    return include;
}

function sameSet(a: string[], b: string[]): boolean {
    const known = new Set(b);
    return a.length === known.size && a.every((item) => known.has(item));
}

function sameInclude(a: Include, b: Include): boolean {
    return FLAGS.every((flag) => a[flag] === b[flag]) && LISTS.every((key) => sameSet(a[key], b[key]));
}

// The preset the selection equals, or null once it was changed by hand.
export function activePreset(
    presets: Partial<Record<PresetKey, PresetSpec>>,
    include: Include,
    available: Available,
): PresetKey | null {
    for (const { key } of PRESETS) {
        const spec = presets[key];
        if (spec && sameInclude(include, applyPreset(spec, available))) return key;
    }
    return null;
}

export function toggled(list: string[], item: string): string[] {
    return list.includes(item) ? list.filter((x) => x !== item) : [...list, item];
}

// --- the rows of the lists ---------------------------------------------------

export interface PickRow {
    value: string; // what the request carries: an id, a name or a model
    id: string; // shown first
    tag: string;
    text: string;
    checked: boolean;
    extra: boolean; // a model that is not in the run
}

// Active candidates of the run, then candidates that were removed from it.
export function candidateRows(available: Available, include: Include): PickRow[] {
    const chosen = new Set(include.candidates);
    const added = new Set(include.extraModels);
    return [
        ...available.candidates.map((c) => ({
            value: c.id,
            id: c.id,
            tag: c.label,
            text: c.provider,
            checked: chosen.has(c.id),
            extra: false,
        })),
        ...available.removed_candidates.map((c) => ({
            value: c.model,
            id: c.id,
            tag: c.label,
            text: `${c.provider} · removed from this run`,
            checked: added.has(c.model),
            extra: true,
        })),
    ];
}

export function questionRows(
    available: Available,
    include: Include,
    textOf: (id: string) => string,
): PickRow[] {
    const chosen = new Set(include.questions);
    return available.questions.map((q) => ({
        value: q.id,
        id: q.id,
        tag: q.tag,
        text: textOf(q.id),
        checked: chosen.has(q.id),
        extra: false,
    }));
}

export function parameterRows(available: Available, include: Include): PickRow[] {
    const chosen = new Set(include.parameters);
    return available.parameters.map((p) => ({
        value: p.name,
        id: p.name,
        tag: p.value === null ? "model default" : String(p.value),
        text: p.used_by.length ? p.used_by.join(" · ") : "not set in this run",
        checked: chosen.has(p.name),
        extra: false,
    }));
}

// '2 of 5'
export function groupCount(rows: PickRow[]): string {
    return `${rows.filter((row) => row.checked).length} of ${rows.length}`;
}

// --- the request ---------------------------------------------------------------

// sqlite is always the whole file, so it carries no selection: ids of a
// selection could be stale for it. For the other formats only ids that the run
// still has (and models that can still be added) are sent.
export function requestBody(
    format: ExportFormat,
    include: Include | null,
    available: Available | null,
    extras: readonly string[],
): ExportRequest {
    if (format === "sqlite" || !include || !available) return { format };
    const only = (list: string[], known: readonly string[]) => {
        const set = new Set(known);
        return list.filter((item) => set.has(item));
    };
    return {
        format,
        include: {
            judge: include.judge,
            criteria: include.criteria,
            references: include.references,
            scoring: include.scoring,
            execution: include.execution,
            run_meta: include.run_meta,
            timings: include.timings,
            answers: include.answers,
            grades: include.grades,
            summary: include.summary,
            judge_summary: include.judge_summary,
            candidates: only(
                include.candidates,
                available.candidates.map((c) => c.id),
            ),
            questions: only(
                include.questions,
                available.questions.map((q) => q.id),
            ),
            parameters: only(
                include.parameters,
                available.parameters.map((p) => p.name),
            ),
            extra_models: only(include.extraModels, extras),
        },
    };
}

// --- the preview ---------------------------------------------------------------

// '812 B', '~3 KB', '~1.4 MB'
export function fmtBytes(bytes: number): string {
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `~${Math.round(bytes / 1024)} KB`;
    return `~${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

const plural = (n: number, word: string) => `${n} ${word}${n === 1 ? "" : "s"}`;

// '5 questions · 2 candidates · 10 answers · ~3 KB'
export function summaryLine(preview: Preview): string {
    const { questions = 0, candidates = 0, answers = 0 } = preview.counts;
    const parts = [plural(questions, "question"), plural(candidates, "candidate")];
    if (answers > 0) parts.push(plural(answers, "answer"));
    if (preview.bytes !== null) parts.push(fmtBytes(preview.bytes));
    return parts.join(" · ");
}

export interface Verdict {
    text: string;
    ok: boolean;
    detail: string;
}

// Whether a jsonl file can be run, and what it leaves out. Other formats have no verdict.
export function verdictOf(preview: Preview): Verdict | null {
    const check = preview.check;
    if (!check) return null;
    if (!check.runnable) {
        if (check.importable) {
            return {
                text: "partial config",
                ok: true,
                detail: check.reason ? `imports into setup · ${check.reason}` : "imports into setup",
            };
        }
        return { text: "not importable", ok: false, detail: check.reason ?? "" };
    }
    const left = preview.omitted.length
        ? `left out of the setup: ${preview.omitted.join(" · ")}`
        : "a complete run description";
    const detail = check.importable ? left : `${left} · ${check.reason ?? ""}`;
    return { text: "runnable", ok: check.importable, detail };
}

// Only a PDF has colors, so no other format carries a theme.
export function withTheme(body: ExportRequest, theme: PdfTheme): ExportRequest {
    return body.format === "pdf" ? { ...body, theme } : body;
}
