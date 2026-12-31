// The export tab of a saved run: what to include, the format, the preview and
// the download. The files are made by the server (core/export.py).

import {
    activePreset,
    allIncluded,
    applyPreset,
    type Available,
    candidateRows,
    EXTENSIONS,
    type ExportFormat,
    type ExportRequest,
    FORMAT_HINTS,
    FORMATS,
    type Flag,
    groupCount,
    type Include,
    PREVIEW_HINTS,
    parameterRows,
    type PickRow,
    type Preview,
    PRESETS,
    type PresetKey,
    questionRows,
    requestBody,
    type PdfTheme,
    summaryLine,
    withTheme,
    toggled,
    VIEW_CHARS,
    type Verdict,
    verdictOf,
} from "../export.ts";
import { download, errorText, sendJson, slice } from "./shared.ts";

type Fold = "candidates" | "questions" | "parameters";

// The preview follows the form; the request waits until the clicking stops.
let timer: ReturnType<typeof setTimeout> | null = null;
let token = 0; // ignores a late reply of a superseded request
let lastKey = "";

const message = (data: Record<string, unknown>, status: number) =>
    typeof data.error === "string" ? data.error : `request failed (${status})`;

function post(url: string, body: ExportRequest): Promise<Response> {
    return fetch(url, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
    });
}

async function failure(response: Response): Promise<Error> {
    const data = (await response.json().catch(() => ({}))) as Record<string, unknown>;
    return new Error(message(data, response.status));
}

export function exportSlice() {
    return slice({
        exportPresets: PRESETS,
        exportFormats: FORMATS,
        exportFormat: "jsonl" as ExportFormat,
        exportPdfTheme: "light" as PdfTheme,
        exportInclude: null as Include | null,
        // What the first reply taught: the choices of this run and the presets.
        exportMeta: null as { available: Available; presets: Preview["presets"] } | null,
        exportPreview: null as Preview | null,
        exportLoading: false,
        exportError: "",
        exportBusy: false,
        exportFull: null as string | null, // the whole text, when `show all` was pressed
        exportFullCut: false,
        exportCopied: false,
        exportFolds: { candidates: false, questions: false, parameters: false } as Record<Fold, boolean>,

        // sqlite is the whole run file: no selection applies to it.
        get exportApplies(): boolean {
            return this.exportFormat !== "sqlite";
        },

        get exportExtras(): string[] {
            const removed = this.exportMeta?.available.removed_candidates ?? [];
            return Array.from(new Set(removed.map((c) => c.model)));
        },

        get exportBody(): ExportRequest {
            const body = requestBody(
                this.exportFormat,
                this.exportInclude,
                this.exportMeta?.available ?? null,
                this.exportExtras,
            );
            return withTheme(body, this.exportPdfTheme);
        },

        // Empty while there is nothing to show; else the request, per run.
        get exportKey(): string {
            const id = this.activeRunId;
            if (this.view !== "results" || this.resultsTab !== "export" || !id || !this.canEdit) {
                return "";
            }
            return JSON.stringify({ run: id, body: this.exportBody });
        },

        get exportActive(): PresetKey | null {
            const meta = this.exportMeta;
            if (!meta || !this.exportInclude) return null;
            return activePreset(meta.presets, this.exportInclude, meta.available);
        },

        get exportCandidateRows(): PickRow[] {
            const meta = this.exportMeta;
            const include = this.exportInclude;
            return meta && include ? candidateRows(meta.available, include) : [];
        },

        get exportQuestionRows(): PickRow[] {
            const meta = this.exportMeta;
            const include = this.exportInclude;
            if (!meta || !include) return [];
            const texts = new Map((this.results?.questions_results ?? []).map((q) => [q.id, q.question]));
            return questionRows(meta.available, include, (id) => texts.get(id) ?? "");
        },

        get exportParameterRows(): PickRow[] {
            const meta = this.exportMeta;
            const include = this.exportInclude;
            return meta && include ? parameterRows(meta.available, include) : [];
        },

        exportCount(rows: PickRow[]): string {
            return groupCount(rows);
        },

        get exportReferences(): string {
            const refs = this.exportMeta?.available.references;
            return refs ? `${refs.provided} provided · ${refs.generated} generated` : "";
        },

        get exportFormatHint(): string {
            return FORMAT_HINTS[this.exportFormat];
        },

        get exportPreviewHint(): string {
            return this.exportLoading ? "updating…" : PREVIEW_HINTS[this.exportFormat];
        },

        get exportSummary(): string {
            return this.exportPreview ? summaryLine(this.exportPreview) : "";
        },

        get exportVerdict(): Verdict | null {
            return this.exportPreview ? verdictOf(this.exportPreview) : null;
        },

        get exportTables(): { name: string; rows: number }[] {
            const tables = this.exportPreview?.tables ?? {};
            return Object.entries(tables).map(([name, rows]) => ({ name, rows }));
        },

        // --- the selection --------------------------------------------------

        pickPreset(key: PresetKey): void {
            const meta = this.exportMeta;
            const spec = meta?.presets[key];
            if (!meta || !spec) return;
            this.exportInclude = applyPreset(spec, meta.available);
            this.pickFormat(spec.format);
        },

        pickFormat(format: ExportFormat): void {
            this.exportFormat = format;
            this.exportFull = null;
        },

        setFlag(flag: Flag, on: boolean): void {
            if (this.exportInclude) this.exportInclude = { ...this.exportInclude, [flag]: on };
        },

        toggleRow(list: Fold, row: PickRow): void {
            const include = this.exportInclude;
            if (!include) return;
            const key = row.extra ? "extraModels" : list;
            this.exportInclude = { ...include, [key]: toggled(include[key], row.value) };
        },

        // `all` and `none` of a list. The candidates take the models that are
        // not in the run along: they are rows of the same list.
        setAll(list: Fold, on: boolean): void {
            const meta = this.exportMeta;
            const include = this.exportInclude;
            if (!meta || !include) return;
            const full = allIncluded(meta.available);
            const next = { ...include, [list]: on ? full[list] : [] };
            if (list === "candidates") next.extraModels = on ? this.exportExtras : [];
            this.exportInclude = next;
        },

        toggleExportFold(list: Fold): void {
            this.exportFolds[list] = !this.exportFolds[list];
        },

        resetExport(): void {
            token += 1;
            lastKey = "";
            this.exportFormat = "jsonl";
            this.exportInclude = null;
            this.exportMeta = null;
            this.exportPreview = null;
            this.exportLoading = false;
            this.exportError = "";
            this.exportFull = null;
        },

        // --- the preview -----------------------------------------------------

        // The preview follows the form while the export tab is open.
        watchExport(): void {
            Alpine.effect(() => {
                const key = this.exportKey;
                if (key === lastKey) return;
                lastKey = key;
                if (timer) clearTimeout(timer);
                if (!key) {
                    token += 1;
                    this.exportLoading = false;
                    return;
                }
                this.exportLoading = true;
                timer = setTimeout(() => void this.refreshExport(key), 250);
            });
        },

        async refreshExport(key: string): Promise<void> {
            const mine = ++token;
            const { run, body } = JSON.parse(key) as { run: string; body: ExportRequest };
            this.exportError = "";
            let first = false;
            try {
                const reply = await sendJson(
                    "POST",
                    `/api/results/${encodeURIComponent(run)}/export/preview`,
                    body,
                );
                if (mine !== token) return;
                if (!reply.ok) throw new Error(message(reply.data, reply.status));
                const preview = reply.data as unknown as Preview;
                if (!this.exportMeta) {
                    // The first reply only teaches what the run offers: the form
                    // starts from the first preset, and its own preview follows.
                    first = true;
                    this.exportMeta = { available: preview.available, presets: preview.presets };
                    const start = PRESETS[0].key;
                    this.exportInclude = applyPreset(preview.presets[start], preview.available);
                    this.exportFormat = preview.presets[start].format;
                    return;
                }
                this.exportPreview = preview;
                this.exportFull = null;
            } catch (e) {
                if (mine === token) {
                    this.exportError = errorText(e);
                    this.exportPreview = null;
                }
            } finally {
                if (mine === token && !first) this.exportLoading = false;
            }
        },

        // --- the file ----------------------------------------------------------

        get exportUrl(): string {
            return `/api/results/${encodeURIComponent(this.activeRunId ?? "")}/export`;
        },

        async runExportAction(action: () => Promise<void>): Promise<void> {
            if (this.exportBusy) return;
            this.exportBusy = true;
            this.exportError = "";
            try {
                await action();
            } catch (e) {
                this.exportError = errorText(e);
            } finally {
                this.exportBusy = false;
            }
        },

        async downloadExport(): Promise<void> {
            await this.runExportAction(async () => {
                const response = await post(this.exportUrl, this.exportBody);
                if (!response.ok) throw await failure(response);
                const blob = await response.blob();
                const name = `${this.activeRunId}.${EXTENSIONS[this.exportFormat]}`;
                download(blob, name, blob.type);
                this.announce(`exported ${name}`);
            });
        },

        async exportText(): Promise<string> {
            const response = await post(this.exportUrl, this.exportBody);
            if (!response.ok) throw await failure(response);
            return response.text();
        },

        async showFullExport(): Promise<void> {
            await this.runExportAction(async () => {
                const text = await this.exportText();
                this.exportFull = text.slice(0, VIEW_CHARS);
                this.exportFullCut = text.length > VIEW_CHARS;
            });
        },

        async copyExport(): Promise<void> {
            await this.runExportAction(async () => {
                this.exportCopied = await this.copyText(await this.exportText());
                setTimeout(() => (this.exportCopied = false), 1500);
            });
        },
    });
}

export type ExportSlice = ReturnType<typeof exportSlice>;
