// A judge away from this machine: where its data goes, the checks of its
// provider, the budget and the request preview.

import { type ProviderTest, parseConfirmation } from "../providers.ts";
import {
    type Budget,
    budgetFigures as figuresOf,
    preflightMeta as metaOf,
    type PreflightCheck,
    type Preview,
    previewText,
    type Route,
    routeOf,
} from "../remote.ts";
import type { Figure } from "../report.ts";
import type { EvaluatePayload } from "./setup.ts";
import { errorText, slice } from "./shared.ts";

// The estimate of the budget follows the form; the request waits until the typing stops.
let estimateTimer: ReturnType<typeof setTimeout> | null = null;
let estimateToken = 0; // ignores a late reply of a superseded request
let estimateKeyLast = "";

export function remoteSlice() {
    return slice({
        judgeTest: null as ProviderTest | null,
        judgeTestKey: "", // the judge the test was made for
        preflightBusy: false,
        preflightError: "",
        budget: null as Budget | null,
        preview: null as Preview | null,
        estimating: false,
        estimateError: "",

        // The data of a run reaches another machine: a judge on the network, or a
        // cloud model of the local ollama. Otherwise there is no route to show.
        get route(): Route | null {
            const host = this.judgeHost;
            if (!host) return null;
            const cloud = Boolean(this.judgeModel?.cloud);
            return routeOf(
                {
                    leaves: cloud || host.exposure === "network",
                    cloud,
                    private: host.private,
                    baseUrl: host.base_url,
                },
                this.selected.length,
                this.candidateHost?.label ?? "",
            );
        },

        // Worth a budget: the judge works elsewhere, so its calls cost time or money.
        get remoteJudge(): boolean {
            return this.route !== null || this.judgeHost?.lane === "parallel";
        },

        get preflightKey(): string {
            return `${this.judgeProviderId}\n${this.judgeName}`;
        },

        // The last test of the judge, while the judge is still the same.
        get preflight(): ProviderTest | null {
            return this.judgeTestKey === this.preflightKey ? this.judgeTest : null;
        },

        preflightMeta(check: PreflightCheck): string {
            return metaOf(check);
        },

        // The test of the judge: structured output, seed, temperature, token usage.
        async runPreflight(): Promise<void> {
            const host = this.judgeHost;
            if (!host || !this.judgeName || this.judgeConfirmation) return;
            const key = this.preflightKey;
            this.preflightError = "";
            this.preflightBusy = true;
            try {
                const response = await fetch(`/api/providers/${encodeURIComponent(host.id)}/test`, {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ model: this.judgeName, profile: "judge" }),
                });
                const data = await response.json().catch(() => ({}));
                if (!response.ok) {
                    if (parseConfirmation(response.status, data)) void this.loadProviders();
                    throw new Error(data.error || `request failed (${response.status})`);
                }
                this.judgeTest = data as ProviderTest;
                this.judgeTestKey = key;
                this.announce(this.judgeTest.ok ? "connection test passed." : "connection test failed.");
            } catch (e) {
                this.preflightError = errorText(e);
            } finally {
                this.preflightBusy = false;
            }
        },

        // Empty while there is nothing to estimate: a judge that keeps the data
        // here and works on this hardware has no budget to show.
        get estimateKey(): string {
            const host = this.judgeHost;
            if (!host || !this.remoteJudge || this.judgeConfirmation) return "";
            const payload = this.buildPayload(true);
            const ready = payload.judges[0].model && payload.candidate_provider && payload.candidates.length;
            if (!ready || !payload.test_cases.length) return "";
            return JSON.stringify({ payload, prices: [host.price_in, host.price_out] });
        },

        async refreshEstimate(key: string): Promise<void> {
            const token = ++estimateToken;
            this.estimating = true;
            const { payload } = JSON.parse(key) as { payload: EvaluatePayload };
            const post = async (url: string) => {
                try {
                    const response = await fetch(url, {
                        method: "POST",
                        headers: { "Content-Type": "application/json" },
                        body: JSON.stringify(payload),
                    });
                    const data = await response.json().catch(() => ({}));
                    return { ok: response.ok, data };
                } catch (e) {
                    return { ok: false, data: { error: errorText(e) } };
                }
            };
            const [budget, preview] = await Promise.all([post("/api/budget"), post("/api/preview")]);
            if (token !== estimateToken) return;
            this.estimating = false;
            this.budget = budget.ok ? (budget.data as Budget) : null;
            this.preview = preview.ok ? (preview.data as Preview) : null;
            const failed = !budget.ok ? budget : !preview.ok ? preview : null;
            this.estimateError = failed ? failed.data.error || "the estimate failed." : "";
        },

        get budgetFigures(): Figure[] {
            if (!this.budget) return [];
            // Only an api has prices to set; any other judge is not priced.
            const priced = this.judgeHost?.kind === "openai_compat";
            return figuresOf(this.budget, priced ? this.judgeName : null);
        },

        get previewBody(): string {
            return this.preview ? previewText(this.preview) : "";
        },

        // The estimate follows the form; the request waits until the typing stops.
        watchEstimate(): void {
            Alpine.effect(() => {
                const key = this.estimateKey;
                if (key === estimateKeyLast) return;
                estimateKeyLast = key;
                if (estimateTimer) clearTimeout(estimateTimer);
                if (!key) {
                    estimateToken += 1;
                    this.budget = null;
                    this.preview = null;
                    this.estimateError = "";
                    this.estimating = false;
                    return;
                }
                estimateTimer = setTimeout(() => void this.refreshEstimate(key), 400);
            });
        },
    });
}

export type RemoteSlice = ReturnType<typeof remoteSlice>;
