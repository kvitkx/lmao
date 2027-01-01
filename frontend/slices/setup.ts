// The setup form: the providers and their models, the judge, the test cases,
// validation and submit.

import { orderFields, readout, sliderValue } from "../paramcard.ts";
import { type FormCase, type PayloadCase, payloadCase } from "../cases.ts";
import { pad2, shortName, shortNames } from "../names.ts";
import { draftsOf, type Drafts, overrideEntries } from "../overrides.ts";
import { launchOnly, type ParamField, paramsFromForm, readParams, type ParamsPayload } from "../params.ts";
import {
    type CandidateEntry,
    formCase,
    type ImportedProject,
    payloadCandidates,
    planImport,
    PROJECT_FILE_NAME,
    PROJECT_MAX_BYTES,
    PROJECT_TOO_LARGE,
    ProjectFileError,
} from "../project.ts";
import {
    type Confirmation,
    confirmNotice,
    type ModelEntry,
    modelLabel,
    namesByHand,
    type Notice,
    parseConfirmation,
    pendingConfirmation,
    pickDefaultModel,
    type Provider,
    modeLabel,
} from "../providers.ts";
import { hostOf, judgeLatency } from "../remote.ts";
import { download, errorText, slice } from "./shared.ts";

// A case of the setup form: every field is there.
interface TestCase extends FormCase {
    id: number;
    qid: string; // the question id of an imported project; "" lets the server choose
    tag: string;
    question: string;
    rationale: string;
    reference: string;
    open: boolean;
}

// The parameters of a run are part of the payload only when the form changed them.
export interface EvaluatePayload extends Omit<ParamsPayload, "judge_params"> {
    judges: { id: string; provider: string; model: string; params?: ParamsPayload["judge_params"] }[];
    reference_judge: string | null;
    summary_judge: string | null;
    candidate_provider: string;
    candidates: string[] | CandidateEntry[];
    base_rationale: string;
    test_cases: PayloadCase[];
}

interface ChecklistRow {
    key: string;
    label: string;
    state: string;
    meta: string;
}

type SetupSection = "judge" | "candidates" | "criteria" | "cases" | "params";

let caseCounter = 0;
// Providers whose models are being asked for: one request each at a time.
const asking = new Set<string>();

// `fields`: values of an imported case (see formCase in project.ts).
const newCase = (fields: Partial<TestCase> = {}): TestCase => ({
    id: ++caseCounter,
    qid: "",
    tag: "",
    question: "",
    rationale: "",
    reference: "",
    open: true,
    ...fields,
});

export function setupSlice() {
    return slice({
        names: {} as Record<string, string>, // full model name -> display name (see shortNames)
        modelLists: {} as Record<string, ModelEntry[]>, // provider id -> its models; absent: not asked
        modelErrors: {} as Record<string, string>,
        modelsLoading: {} as Record<string, boolean>,
        judgeProviderId: "",
        judge: "", // the judge model, as the provider names it
        candidateProviderId: "",
        selected: [] as string[],
        imported: [] as CandidateEntry[], // identity of imported candidates
        drafts: {} as Drafts, // the typed overrides, by model
        openOverride: "",
        baseRationale: "",
        cases: [newCase()] as TestCase[],
        formError: "",
        projectError: "", // import / export of the project file
        projectNotice: "", // what an import could not take over
        projectBusy: false,
        // true: folded by the user. Never folded by the page itself.
        setupFolds: {
            judge: false,
            candidates: false,
            criteria: true,
            cases: false,
            params: false,
        } as Record<SetupSection, boolean>,
        submitting: false,

        // --- providers and models -------------------------------------------

        get judgeHost(): Provider | null {
            return this.providers.find((p) => p.id === this.judgeProviderId) ?? null;
        },

        get candidateHost(): Provider | null {
            return this.providers.find((p) => p.id === this.candidateProviderId) ?? null;
        },

        get judgeModels(): ModelEntry[] {
            return this.modelLists[this.judgeProviderId] ?? [];
        },

        get candidateModels(): ModelEntry[] {
            return this.modelLists[this.candidateProviderId] ?? [];
        },

        get judgeModel(): ModelEntry | null {
            return this.judgeModels.find((m) => m.name === this.judge) ?? null;
        },

        get judgeName(): string {
            return this.judge.trim();
        },

        // The judge of an api is typed; the others are chosen from the list.
        get judgeByHand(): boolean {
            const host = this.judgeHost;
            return host !== null && namesByHand(host);
        },

        get selectedCloud(): ModelEntry | null {
            const byName = new Map(this.candidateModels.map((m) => [m.name, m]));
            for (const name of this.selected) {
                const entry = byName.get(name);
                if (entry?.cloud) return entry;
            }
            return null;
        },

        get judgeConfirmation(): Confirmation | null {
            const host = this.judgeHost;
            return host ? pendingConfirmation(host, this.judgeModel) : null;
        },

        get candidateConfirmation(): Confirmation | null {
            const host = this.candidateHost;
            return host ? pendingConfirmation(host, this.selectedCloud) : null;
        },

        // While the destination is not confirmed no model is asked for.
        get judgeDestinationPending(): boolean {
            return this.judgeConfirmation?.what === "url";
        },

        get judgeNotice(): Notice | null {
            const host = this.judgeHost;
            const pending = this.judgeConfirmation;
            return host && pending ? confirmNotice(pending, host.label, this.judgeName) : null;
        },

        get candidateNotice(): Notice | null {
            const host = this.candidateHost;
            const pending = this.candidateConfirmation;
            if (!host || !pending) return null;
            return confirmNotice(pending, host.label, this.selectedCloud?.name ?? null);
        },

        orderFields,
        readout,
        sliderValue,

        get judgeMode(): string {
            const name = this.judgeName;
            const cloud = this.judgeModels.some((m) => m.name === name && m.cloud);
            return modeLabel(this.judgeHost, cloud);
        },

        get candidateMode(): string {
            const cloud = this.candidateModels.some((m) => this.selected.includes(m.name) && m.cloud);
            return modeLabel(this.candidateHost, cloud);
        },

        get judgeLoading(): boolean {
            return Boolean(this.modelsLoading[this.judgeProviderId]);
        },

        // Why a provider that is confirmed has no models to choose from.
        emptyListText(host: Provider | null): string {
            if (!host || !host.confirmed) return "";
            const list = this.modelLists[host.id];
            if (list === undefined || list.length > 0) return "";
            return this.modelErrors[host.id] || `no models on ${host.label}. is it running? test it in settings.`;
        },

        get judgeListProblem(): string {
            return this.judgeByHand ? "" : this.emptyListText(this.judgeHost);
        },

        get candidateProblem(): string {
            return this.emptyListText(this.candidateHost);
        },

        label(model: string): string {
            return this.names[model] || shortName(model);
        },

        modelLabelOf(model: ModelEntry): string {
            return modelLabel((name) => this.label(name), model);
        },

        pickJudgeProvider(id: string): void {
            this.judgeProviderId = id;
            this.judge = "";
        },

        pickCandidateProvider(id: string): void {
            this.candidateProviderId = id;
            this.selected = [];
            this.imported = [];
            this.drafts = {};
        },

        hasVariants(model: string): boolean {
            return this.imported.filter((e) => e.model === model).length > 1;
        },

        overrideFields(model: string): ParamField[] {
            const id = this.imported.find((e) => e.model === model)?.provider ?? this.candidateProviderId;
            const kinds = { candidate: this.providers.find((p) => p.id === id)?.kind ?? null, judge: null };
            const group = this.paramGroups.find((g) => g.scope === "candidate");
            return (group?.fields ?? []).filter((f) => !launchOnly(f, kinds));
        },

        draftOf(model: string, key: string): string {
            return this.drafts[model]?.[key] ?? "";
        },

        setDraft(model: string, key: string, value: string): void {
            this.drafts[model] = { ...this.drafts[model], [key]: value };
        },

        overrideNote(model: string): string {
            if (this.hasVariants(model)) return "variants from the file";
            const n = Object.values(this.drafts[model] ?? {}).filter((v) => v.trim()).length;
            return n ? `${n} overridden` : "";
        },

        resetOverride(model: string): void {
            // The imported entry stays: it holds the provider, id and label.
            delete this.drafts[model];
        },

        forgetUnselected(): void {
            const kept = new Set(this.selected);
            this.imported = this.imported.filter((e) => kept.has(e.model));
            for (const model of Object.keys(this.drafts)) if (!kept.has(model)) delete this.drafts[model];
        },

        get overrides() {
            return overrideEntries(this.selected, this.imported, this.drafts, (m) => this.overrideFields(m));
        },

        // The choices follow what is connected: the providers first, then their
        // models. Everything that is no longer there is replaced or dropped.
        syncChoices(): void {
            const ids = this.providers.map((p) => p.id);
            if (!ids.includes(this.judgeProviderId)) this.judgeProviderId = ids[0] ?? "";
            if (!ids.includes(this.candidateProviderId)) this.candidateProviderId = ids[0] ?? "";

            for (const id of new Set([this.judgeProviderId, this.candidateProviderId])) {
                const host = this.providers.find((p) => p.id === id);
                if (host?.confirmed && this.modelLists[id] === undefined) void this.loadModelsOf(id);
            }

            const judgeHost = this.judgeHost;
            const judgeList = this.modelLists[this.judgeProviderId];
            if (
                judgeHost &&
                !namesByHand(judgeHost) &&
                judgeList &&
                !judgeList.some((m) => m.name === this.judge)
            ) {
                this.judge = pickDefaultModel(judgeList);
            }

            const candidateList = this.modelLists[this.candidateProviderId];
            if (candidateList) {
                const kept = this.selected.filter(
                    (name) =>
                        candidateList.some((m) => m.name === name) ||
                        this.imported.some(
                            (e) => e.model === name && e.provider !== this.candidateProviderId,
                        ),
                );
                if (kept.length !== this.selected.length) this.selected = kept;
            }
        },

        async loadModelsOf(id: string): Promise<void> {
            if (asking.has(id)) return;
            asking.add(id);
            this.modelsLoading = { ...this.modelsLoading, [id]: true };
            try {
                const response = await fetch(`/api/providers/${encodeURIComponent(id)}/models`);
                const data = await response.json().catch(() => ({}));
                if (response.status === 409) {
                    // The view of the provider was behind: it says what to confirm.
                    void this.loadProviders();
                    return;
                }
                if (!response.ok) throw new Error(data.error || `request failed (${response.status})`);
                this.setModels(id, Array.isArray(data.models) ? (data.models as ModelEntry[]) : []);
            } catch (e) {
                console.error("Failed to load the models:", e);
                this.modelErrors = { ...this.modelErrors, [id]: errorText(e) };
                this.setModels(id, []);
            } finally {
                asking.delete(id);
                this.modelsLoading = { ...this.modelsLoading, [id]: false };
            }
        },

        setModels(id: string, models: ModelEntry[]): void {
            this.modelLists = { ...this.modelLists, [id]: models };
            this.names = shortNames(
                Object.values(this.modelLists)
                    .flat()
                    .map((m) => m.name),
            );
        },

        // The next sync asks for the models again: the address or the key changed,
        // or the user wants to look again.
        forgetModels(id: string): void {
            const without = <T>(map: Record<string, T>) =>
                Object.fromEntries(Object.entries(map).filter(([key]) => key !== id));
            this.modelLists = without(this.modelLists);
            this.modelErrors = without(this.modelErrors);
        },

        async confirmJudge(): Promise<void> {
            const pending = this.judgeConfirmation;
            if (pending && !(await this.confirmProvider(pending.provider, pending.what))) {
                this.formError = this.providersError;
            }
        },

        async confirmCandidates(): Promise<void> {
            const pending = this.candidateConfirmation;
            if (pending && !(await this.confirmProvider(pending.provider, pending.what))) {
                this.formError = this.providersError;
            }
        },

        // The line of the topbar while nothing runs.
        get idleStatus(): { tone: string; text: string } {
            const host = this.candidateHost;
            if (!host) return { tone: "text-warn", text: "no provider connected" };
            if (!host.confirmed) return { tone: "text-warn", text: `${host.label} · not confirmed` };
            const list = this.modelLists[host.id];
            if (list === undefined) {
                return { tone: "text-fg-muted", text: `${host.label} · loading models…` };
            }
            if (list.length === 0) return { tone: "text-warn", text: `${host.label} · no models` };
            const parts = [`${host.label} · ${list.length} model${list.length === 1 ? "" : "s"}`];
            const judge = this.judgeHost;
            const latency = this.judgeByHand ? judgeLatency(this.preflight) : null;
            if (judge && latency !== null) parts.push(`judge ${hostOf(judge.base_url)} ${latency} ms`);
            return { tone: "text-fg-muted", text: parts.join(" · ") };
        },

        // First screen: the state of the form as status rows.
        get checklist(): ChecklistRow[] {
            const host = this.judgeHost;
            const pending = this.judgeConfirmation;
            let judge: { state: string; meta: string };
            if (!this.providersLoaded) judge = { state: "queued", meta: "loading providers…" };
            else if (this.providers.length === 0) judge = { state: "error", meta: "no provider connected" };
            else if (!host) judge = { state: "queued", meta: "not selected" };
            else if (pending) {
                const meta =
                    pending.what === "cloud"
                        ? `confirm the cloud route of ${this.judgeName}`
                        : `confirm the destination of ${host.label}`;
                judge = { state: "queued", meta };
            } else if (!this.judgeName) {
                let meta = "choose a judge model";
                if (this.judgeByHand) meta = "set the judge model";
                else if (this.modelLists[host.id] === undefined) meta = "loading models…";
                judge = { state: "queued", meta };
            } else {
                judge = { state: "done", meta: `${this.label(this.judgeName)} · ${host.label}` };
            }

            const picked = this.selected.length;
            const asked = this.candidateConfirmation;
            let candidates: { state: string; meta: string };
            if (this.providers.length === 0) candidates = { state: "queued", meta: "no runtime" };
            else if (asked) {
                const where = this.candidateHost?.label ?? "";
                candidates = {
                    state: "queued",
                    meta: asked.what === "cloud" ? "confirm the cloud route" : `confirm the destination of ${where}`,
                };
            } else {
                candidates = picked
                    ? { state: "done", meta: `${picked} selected` }
                    : { state: "queued", meta: "none selected" };
            }

            const ready = this.cases.filter((c) => c.question.trim()).length;
            const cases =
                ready === this.cases.length
                    ? { state: "done", meta: `${ready} ready` }
                    : { state: "queued", meta: `${ready} of ${this.cases.length} ready` };

            const all = [judge, candidates, cases].every((r) => r.state === "done");
            let runRow = { state: all ? "ready" : "", meta: all ? "press run evaluation" : "" };
            if (this.busy) {
                runRow = { state: "running", meta: `${this.run.done} / ${this.run.total} steps` };
            }
            return [
                { key: "judge", label: "01 judge", ...judge },
                { key: "candidates", label: "02 candidates", ...candidates },
                { key: "cases", label: "03 test cases", ...cases },
                { key: "run", label: "04 run evaluation", ...runRow },
            ];
        },

        addCase(): void {
            // Collapse the finished ones, never one that is still empty.
            this.cases.forEach((c) => {
                if (c.question.trim()) c.open = false;
            });
            this.cases.push(newCase());
        },

        removeCase(id: number): void {
            if (this.cases.length > 1) {
                this.cases = this.cases.filter((c) => c.id !== id);
            }
        },

        // The whole setup as a project file. The server builds it, so it is the
        // file `run evaluation` would start from.
        async exportProject(): Promise<void> {
            this.projectError = "";
            this.projectNotice = "";
            const problem = this.validate();
            if (problem) {
                this.projectError = problem;
                return;
            }
            this.projectBusy = true;
            try {
                const response = await fetch("/api/project/export", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(this.buildPayload()),
                });
                const data = await response.json().catch(() => ({}));
                if (!response.ok) {
                    throw new Error(data.error || `request failed (${response.status})`);
                }
                download(String(data.text), data.filename || PROJECT_FILE_NAME, "application/x-ndjson");
            } catch (e) {
                this.projectError = errorText(e);
            } finally {
                this.projectBusy = false;
            }
        },

        // The file replaces the whole setup. The server reads it, and names the
        // line of a problem.
        async importProject(event: Event): Promise<void> {
            const input = event.target as HTMLInputElement;
            const file = input.files?.[0];
            if (!file) return;
            this.projectError = "";
            this.projectNotice = "";
            this.projectBusy = true;
            try {
                // Checked before the file is read.
                if (file.size > PROJECT_MAX_BYTES) throw new ProjectFileError(PROJECT_TOO_LARGE);
                const response = await fetch("/api/project/import", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ text: await file.text() }),
                });
                const data = await response.json().catch(() => ({}));
                if (!response.ok) {
                    throw new Error(data.error || `request failed (${response.status})`);
                }
                await this.applyProject(data as ImportedProject);
            } catch (e) {
                const known = e instanceof ProjectFileError || e instanceof Error;
                if (!known) console.error("Failed to import the project:", e);
                this.projectError = known ? errorText(e) : "could not read the file.";
            } finally {
                input.value = ""; // the same file can be chosen again
                this.projectBusy = false;
            }
        },

        async applyProject(project: ImportedProject): Promise<void> {
            const ids = [
                ...(project.judges ?? []).map((j) => j.provider),
                project.candidate_provider,
                ...(project.candidate_entries ?? []).map((e) => e.provider),
            ].filter(
                (id): id is string => typeof id === "string",
            );
            for (const id of new Set(ids)) {
                const host = this.providers.find((p) => p.id === id);
                if (host?.confirmed && this.modelLists[id] === undefined) await this.loadModelsOf(id);
            }
            const present = new Set(project.present ?? []);
            const plan = planImport(project, this.providers, this.modelLists);
            const merged: string[] = [];

            if (plan.judgeProvider !== null) {
                this.judgeProviderId = plan.judgeProvider;
                this.judge = plan.judge ?? "";
                merged.push("judge");
            }
            if (plan.candidateProvider !== null) {
                if (this.candidateProviderId === plan.candidateProvider) {
                    this.selected = Array.from(new Set([...this.selected, ...plan.selected]));
                } else {
                    this.candidateProviderId = plan.candidateProvider;
                    this.selected = plan.selected;
                    this.imported = [];
                    this.drafts = {};
                }
                // A model of this file replaces what an earlier one said about it.
                this.imported = [
                    ...this.imported.filter((e) => !plan.selected.includes(e.model)),
                    ...plan.entries,
                ];
                for (const model of plan.selected) {
                    const own = plan.entries.filter((e) => e.model === model);
                    if (own.length === 1) this.drafts[model] = draftsOf(own[0] as CandidateEntry);
                    else delete this.drafts[model];
                }
                merged.push("candidates");
            }
            if (project.base_rationale !== undefined && (present.size === 0 || present.has("criteria"))) {
                this.baseRationale = project.base_rationale;
                merged.push("criteria");
            }
            if (project.test_cases && project.test_cases.length > 0) {
                const incoming = project.test_cases.map((c) => newCase({ ...formCase(c), open: false }));
                const onlyBlank =
                    this.cases.length === 1 && !this.cases[0].question.trim() && !this.cases[0].tag.trim();
                this.cases = onlyBlank ? incoming : [...this.cases, ...incoming];
                merged.push(`${incoming.length} question${incoming.length === 1 ? "" : "s"}`);
            }
            if (
                present.has("params") ||
                present.has("judge") ||
                present.has("candidates") ||
                present.has("scoring") ||
                present.has("execution")
            ) {
                const judgeParams = project.judges?.[0]?.params ?? project.judge_params;
                const patch = paramsFromForm(this.paramGroups, {
                    candidate_params: project.candidate_params ?? {},
                    judge_params: judgeParams ?? {},
                    scoring: project.scoring ?? {},
                    execution: project.execution ?? {},
                });
                const next = { ...this.paramValues };
                for (const key of Object.keys(patch)) {
                    if (
                        (project.candidate_params && key in project.candidate_params) ||
                        (judgeParams && key in judgeParams) ||
                        (project.scoring && key in project.scoring) ||
                        (project.execution && key in project.execution)
                    ) {
                        next[key] = patch[key];
                    }
                }
                this.paramValues = next;
                for (const group of this.paramGroups) {
                    if (this.paramGroupChanged(group)) this.paramGroupOpen[group.scope] = true;
                }
                merged.push("parameters");
            }
            this.projectNotice = plan.notes.join(" · ");
            const summary = merged.length ? merged.join(", ") : "project";
            this.announce(`imported ${summary}`);
        },

        toggleSetup(section: SetupSection): void {
            this.setupFolds[section] = !this.setupFolds[section];
        },

        // The first problem of the form and the section it is in.
        problem(): { section: SetupSection; text: string } | null {
            const judge = (text: string) => ({ section: "judge" as const, text });
            const candidates = (text: string) => ({ section: "candidates" as const, text });
            const asked = (c: Confirmation) =>
                c.what === "cloud" ? "confirm the cloud route first." : "confirm the destination first.";

            if (this.providers.length === 0) return judge("connect a provider first.");
            if (!this.judgeHost) return judge("choose a provider for the judge.");
            if (this.judgeConfirmation) return judge(asked(this.judgeConfirmation));
            if (!this.judgeName) {
                return judge(this.judgeByHand ? "set the judge model." : "choose a judge model.");
            }
            if (!this.candidateHost) return candidates("choose a provider for the candidates.");
            if (this.candidateConfirmation) return candidates(asked(this.candidateConfirmation));
            if (this.selected.length === 0) return candidates("select at least one candidate.");
            const index = this.cases.findIndex((c) => !c.question.trim());
            if (index !== -1) {
                this.cases[index].open = true;
                return { section: "cases", text: `case ${pad2(index)}: the question is empty.` };
            }
            const wrong = this.overrides.error;
            if (wrong) return candidates(wrong);
            const bad = this.paramsResult.error;
            if (bad) {
                for (const group of this.paramGroups) {
                    if (readParams([group], this.paramValues, this.launchOnlyIds).error) {
                        this.paramGroupOpen[group.scope] = true;
                    }
                }
                const judging = this.paramGroups.filter((g) => g.scope === "judge");
                const inJudge = readParams(judging, this.paramValues, this.launchOnlyIds).error;
                return { section: inJudge ? "judge" : "params", text: bad };
            }
            return null;
        },

        // An error is never left inside a section the user folded.
        validate(): string {
            const found = this.problem();
            if (!found) return "";
            this.setupFolds[found.section] = false;
            return found.text;
        },

        // `estimate`: only the cases that have a question, the way the budget and
        // the preview take them while the form is still being filled.
        buildPayload(estimate = false): EvaluatePayload {
            const { judge_params, ...params } = this.paramsResult.payload;
            return {
                // The setup takes one judge: it writes the references and the summary.
                judges: [
                    {
                        id: "judge",
                        provider: this.judgeProviderId,
                        model: this.judgeName,
                        params: judge_params,
                    },
                ],
                reference_judge: "judge",
                summary_judge: "judge",
                candidate_provider: this.candidateProviderId,
                candidates: payloadCandidates(this.selected, this.overrides.entries),
                base_rationale: this.baseRationale.trim(),
                test_cases: this.cases
                    .filter((c) => !estimate || c.question.trim())
                    .map((c) => payloadCase(c)),
                ...params,
            };
        },

        async submit(): Promise<void> {
            this.formError = this.validate();
            if (this.formError || this.busy) return;

            const payload = this.buildPayload();
            this.submitting = true;
            try {
                const response = await fetch("/api/evaluate", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(payload),
                });
                const data = await response.json().catch(() => ({}));
                if (!response.ok) {
                    // What was confirmed elsewhere or is not any more: look again.
                    if (parseConfirmation(response.status, data)) void this.loadProviders();
                    throw new Error(data.error || `request failed (${response.status})`);
                }
                this.startRun(data.task_id, {
                    judge: payload.judges[0].model,
                    cloud: data.mode === "cloud",
                    // The labels the server gave the candidates.
                    candidates: Array.isArray(data.candidates)
                        ? data.candidates
                        : [...this.selected],
                    // The ids the server gave the questions.
                    questions: Array.isArray(data.questions)
                        ? data.questions
                        : payload.test_cases.map((c, i) => c.id ?? `q${i + 1}`),
                });
            } catch (e) {
                this.formError = errorText(e);
            } finally {
                this.submitting = false;
            }
        },
    });
}

export type SetupSlice = ReturnType<typeof setupSlice>;
