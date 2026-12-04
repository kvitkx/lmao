// The setup form: models, the judge, the test cases, validation and submit.

import {
    type FormCase,
    isBlankCase,
    type PayloadCase,
    payloadCase,
} from "../cases.ts";
import { pad2, shortName, shortNames } from "../names.ts";
import { paramsFromForm, type ParamsPayload } from "../params.ts";
import {
    formCase,
    type ImportedProject,
    planImport,
    PROJECT_FILE_NAME,
    PROJECT_MAX_BYTES,
    PROJECT_TOO_LARGE,
    ProjectFileError,
} from "../project.ts";
import { hostOf, judgeChoices as judgeModelsOf, type JudgeProvider } from "../remote.ts";
import { errorText, magic, slice } from "./shared.ts";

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
export interface EvaluatePayload extends ParamsPayload {
    judge: string;
    judge_provider: string;
    candidates: string[];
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

// Saves text as a file through a temporary link.
function download(text: string, name: string): void {
    const url = URL.createObjectURL(new Blob([text], { type: "application/x-ndjson" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = name;
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export function setupSlice() {
    return slice({
        models: [] as string[],
        names: {} as Record<string, string>, // full model name -> display name (see shortNames)
        modelsLoaded: false,
        judge: "",
        judgeProvider: "ollama" as JudgeProvider,
        selected: [] as string[],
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
            criteria: false,
            cases: false,
            params: false,
        } as Record<SetupSection, boolean>,
        submitting: false,

        // First screen: the state of the form as status rows.
        get checklist(): ChecklistRow[] {
            let judge: { state: string; meta: string };
            if (this.judgeProvider === "openai") {
                if (this.connectionEditing) judge = { state: "queued", meta: "editing connection" };
                else if (!this.connectionLoaded) judge = { state: "queued", meta: "loading connection…" };
                else if (!this.connection) judge = { state: "error", meta: "no connection saved" };
                else if (!this.judgeName) judge = { state: "queued", meta: "set the judge model" };
                else judge = { state: "done", meta: `${this.judgeName} · ${hostOf(this.connection.base_url)}` };
            } else if (!this.modelsLoaded) judge = { state: "queued", meta: "loading models…" };
            else if (this.models.length === 0) {
                judge = { state: "error", meta: "no models. is ollama running?" };
            } else if (this.judge) {
                judge = {
                    state: "done",
                    meta: this.label(this.judge) + (this.judgeProvider === "ollama_cloud" ? " · cloud" : ""),
                };
            } else judge = { state: "queued", meta: "not selected" };

            const picked = this.selected.length;
            const candidates = picked
                ? { state: "done", meta: `${picked} selected` }
                : { state: "queued", meta: "none selected" };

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

        label(model: string): string {
            return this.names[model] || shortName(model);
        },

        async loadModels(): Promise<void> {
            this.modelsLoaded = false;
            try {
                const response = await fetch("/api/models");
                const data: { models?: unknown } = await response.json();
                this.models = Array.isArray(data.models) ? (data.models as string[]) : [];
            } catch (e) {
                console.error("Failed to load models:", e);
                this.models = [];
            }
            this.names = shortNames(this.models);
            this.modelsLoaded = true;
            // Let x-for render the <option>s before the value is set.
            await magic(this).$nextTick();
            this.ensureJudge();
            this.selected = this.selected.filter((m) => this.models.includes(m));
        },

        get remoteJudge(): boolean {
            return this.judgeProvider !== "ollama";
        },

        // The model the judge calls name.
        get judgeName(): string {
            return this.judgeProvider === "openai" ? (this.connection?.model ?? "") : this.judge;
        },

        get judgeChoices(): string[] {
            return judgeModelsOf(this.models, this.judgeProvider);
        },

        ensureJudge(): void {
            if (this.judgeProvider === "openai") return;
            const list = this.judgeChoices;
            if (!list.includes(this.judge)) this.judge = list[0] ?? "";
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
                download(String(data.text), data.filename || PROJECT_FILE_NAME);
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
                this.applyProject(data as ImportedProject);
            } catch (e) {
                const known = e instanceof ProjectFileError || e instanceof Error;
                if (!known) console.error("Failed to import the project:", e);
                this.projectError = known ? errorText(e) : "could not read the file.";
            } finally {
                input.value = ""; // the same file can be chosen again
                this.projectBusy = false;
            }
        },

        applyProject(project: ImportedProject): void {
            const provider = project.judge_provider as JudgeProvider;
            const plan = planImport(
                project,
                this.models,
                judgeModelsOf(this.models, provider),
                this.connection ? this.connection.model : null,
            );
            this.judgeProvider = provider;
            if (plan.judge !== null) this.judge = plan.judge;
            this.selected = plan.selected;
            this.baseRationale = project.base_rationale;
            this.cases = project.test_cases.map((c) => newCase({ ...formCase(c), open: false }));
            this.paramValues = paramsFromForm(this.paramGroups, project);
            if (this.paramsResult.changed) this.paramsOpen = true;
            this.projectNotice = plan.notes.join(" · ");
            const n = project.test_cases.length;
            this.announce(`imported a project with ${n} test case${n === 1 ? "" : "s"}`);
        },

        toggleSetup(section: SetupSection): void {
            this.setupFolds[section] = !this.setupFolds[section];
        },

        // The first problem of the form and the section it is in.
        problem(): { section: SetupSection; text: string } | null {
            const judge = (text: string) => ({ section: "judge" as const, text });
            if (this.judgeProvider === "openai") {
                if (!this.connection) return judge("connect the openai api first.");
                if (this.connectionEditing) return judge("save the connection first.");
                if (!this.judgeName) return judge("set the judge model in the connection.");
            } else if (!this.judgeName) {
                return judge("choose a judge model.");
            }
            if (this.selected.length === 0) {
                return { section: "candidates", text: "select at least one candidate." };
            }
            const index = this.cases.findIndex((c) => !c.question.trim());
            if (index !== -1) {
                this.cases[index].open = true;
                return { section: "cases", text: `case ${pad2(index)}: the question is empty.` };
            }
            const bad = this.paramsResult.error;
            if (bad) {
                this.paramsOpen = true;
                return { section: "params", text: bad };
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
            return {
                judge: this.judgeName,
                judge_provider: this.judgeProvider,
                candidates: [...this.selected],
                base_rationale: this.baseRationale.trim(),
                test_cases: this.cases
                    .filter((c) => !estimate || c.question.trim())
                    .map((c) => payloadCase(c)),
                ...this.paramsResult.payload,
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
                    throw new Error(data.error || `request failed (${response.status})`);
                }
                this.startRun(data.task_id, {
                    judge: payload.judge,
                    cloud: payload.judge_provider !== "ollama",
                    candidates: payload.candidates,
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
