// The edits of a saved run: another judge, more or fewer candidates, steps to do
// again. None of them runs a model: the run is left stopped and `resume` does
// the work.

import {
    addableModels,
    type CandidateRow,
    candidateProviderOf,
    candidateRows,
} from "../edits.ts";
import {
    type Confirmation,
    confirmNotice,
    type ModelEntry,
    type Notice,
    parseConfirmation,
    pendingConfirmation,
    type Provider,
} from "../providers.ts";
import { errorText, sendJson, slice } from "./shared.ts";

type ResetKind = "answer" | "grade" | "reference";

export function editsSlice() {
    return slice({
        editProvider: "", // the provider chosen for the new judge; empty: the one of the run
        editJudgeName: "",
        editPicked: [] as string[], // models to add as candidates
        editBusy: false,
        editError: "",
        editNote: "", // what the last edit did

        // A run in progress cannot be edited; a saved one can, also while another runs.
        get canEdit(): boolean {
            if (!this.results) return false;
            return !(this.busy && this.run.id !== null && this.run.id === this.activeRunId);
        },

        // --- the judge --------------------------------------------------------

        get editProviderId(): string {
            return this.editProvider || this.results?.judge_provider || this.providers[0]?.id || "";
        },

        get editHost(): Provider | null {
            return this.providers.find((p) => p.id === this.editProviderId) ?? null;
        },

        get editJudgeModels(): ModelEntry[] {
            return this.modelLists[this.editProviderId] ?? [];
        },

        get editJudgeEntry(): ModelEntry | null {
            return this.editJudgeModels.find((m) => m.name === this.editJudgeName.trim()) ?? null;
        },

        get editConfirmation(): Confirmation | null {
            const host = this.editHost;
            return host ? pendingConfirmation(host, this.editJudgeEntry) : null;
        },

        get editNotice(): Notice | null {
            const host = this.editHost;
            const pending = this.editConfirmation;
            if (!host || !pending) return null;
            return confirmNotice(pending, host.label, this.editJudgeName.trim() || null);
        },

        // The judge the run has now.
        get judgeLine(): string {
            const results = this.results;
            if (!results) return "";
            const where =
                this.providers.find((p) => p.id === results.judge_provider)?.label ??
                results.judge_provider;
            return `${this.label(results.judge_model)} · ${where}`;
        },

        pickEditProvider(id: string): void {
            this.editProvider = id;
            this.editJudgeName = "";
        },

        async confirmEdit(): Promise<void> {
            const pending = this.editConfirmation;
            if (pending && !(await this.confirmProvider(pending.provider, pending.what))) {
                this.editError = this.providersError;
            }
        },

        async changeJudge(): Promise<void> {
            const model = this.editJudgeName.trim();
            if (!model) {
                this.editError = "set the judge model.";
                return;
            }
            const pending = this.editConfirmation;
            if (pending) {
                this.editError =
                    pending.what === "cloud"
                        ? "confirm the cloud route first."
                        : "confirm the destination first.";
                return;
            }
            const results = this.results;
            if (!results) return;
            if (results.judges.length > 1) {
                this.editError = "this run has several judges: change them through the api.";
                return;
            }
            const id = results.judges[0]?.id ?? "judge";
            await this.sendEdit(
                "PUT",
                "/judges",
                {
                    judges: [{ id, provider: this.editProviderId, model }],
                    reference_judge: results.judges.length && !results.reference_judge ? null : id,
                    summary_judge: results.judges.length && !results.summary_judge ? null : id,
                },
                `judge changed to ${this.label(model)}`,
            );
        },

        // --- the candidates ---------------------------------------------------

        get editCandidates(): CandidateRow[] {
            return candidateRows(this.results, (model) => this.label(model));
        },

        // The provider the candidates ran on.
        get editCandidateProviderId(): string {
            return candidateProviderOf(this.results) || this.candidateProviderId;
        },

        get editAddable(): ModelEntry[] {
            const list = this.modelLists[this.editCandidateProviderId] ?? [];
            return addableModels(
                list,
                this.editCandidates.map((c) => c.label),
            );
        },

        // Why there is nothing to pick, or empty.
        get editAddHint(): string {
            const host = this.providers.find((p) => p.id === this.editCandidateProviderId);
            if (!host) return "the provider of the candidates is not connected.";
            if (!host.confirmed) return `confirm the destination of ${host.label} in settings first.`;
            if (this.modelLists[host.id] === undefined) return "loading models…";
            return this.editAddable.length ? "" : `every model of ${host.label} is already a candidate.`;
        },

        async addCandidates(): Promise<void> {
            const models = [...this.editPicked];
            if (!models.length) {
                this.editError = "select at least one model.";
                return;
            }
            const n = models.length;
            await this.sendEdit(
                "POST",
                "/candidates",
                { candidates: models },
                `added ${n} candidate${n === 1 ? "" : "s"}`,
            );
        },

        async removeCandidate(id: string): Promise<boolean> {
            return this.sendEdit(
                "DELETE",
                `/candidates/${encodeURIComponent(id)}`,
                undefined,
                "candidate removed",
            );
        },

        // --- steps to do again ------------------------------------------------

        async redo(kind: ResetKind, question: string, candidate: string | null): Promise<void> {
            const body = { kind, question_id: question, candidate_id: candidate ?? undefined };
            await this.sendEdit("POST", "/resets", body, `${kind} of ${question} will be redone`);
        },

        // --- common -----------------------------------------------------------

        // The models of the providers the edit tab shows are listed once it is open.
        syncEdit(): void {
            if (this.view !== "results" || this.resultsTab !== "edit") return;
            for (const id of new Set([this.editProviderId, this.editCandidateProviderId])) {
                const host = this.providers.find((p) => p.id === id);
                if (host?.confirmed && this.modelLists[id] === undefined) void this.loadModelsOf(id);
            }
        },

        resetEdit(): void {
            this.editProvider = "";
            this.editJudgeName = "";
            this.editPicked = [];
            this.editError = "";
            this.editNote = "";
        },

        // Sends an edit, then shows the run as it is now, on the same tab.
        // True when the edit was made.
        async sendEdit(
            method: "POST" | "PUT" | "DELETE",
            path: string,
            body: unknown,
            note: string,
        ): Promise<boolean> {
            const id = this.activeRunId;
            if (!id || this.editBusy) return false;
            this.editError = "";
            this.editBusy = true;
            try {
                const reply = await sendJson(method, `/api/results/${encodeURIComponent(id)}${path}`, body);
                if (!reply.ok) {
                    const confirmation = parseConfirmation(reply.status, reply.data);
                    if (confirmation) {
                        void this.loadProviders();
                        throw new Error(
                            confirmation.what === "cloud"
                                ? "confirm the cloud route first."
                                : "confirm the destination first (settings).",
                        );
                    }
                    const message = reply.data.error;
                    throw new Error(
                        typeof message === "string" ? message : `request failed (${reply.status})`,
                    );
                }
                const tab = this.resultsTab;
                await this.openRun(id);
                this.resultsTab = tab;
                void this.loadHistory();
                this.editNote = note;
                this.announce(note);
                return true;
            } catch (e) {
                this.editError = errorText(e);
                return false;
            } finally {
                this.editBusy = false;
            }
        },
    });
}

export type EditsSlice = ReturnType<typeof editsSlice>;
