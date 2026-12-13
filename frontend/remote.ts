// A judge away from this machine: where its data goes, the budget of a run, the
// request preview and the checks of its provider. Pure; tested in tests/js/remote.test.ts.

import type { Figure } from "./report.ts";

export function hostOf(url: unknown): string {
    try {
        return new URL(String(url)).host;
    } catch {
        return "";
    }
}

export function isTls(url: unknown): boolean {
    return /^https:/i.test(String(url));
}

// 950 -> '950', 1234 -> '1.2k', 18432 -> '18k', 1300000 -> '1.3M'
export function fmtCount(n: number): string {
    if (n < 1000) return String(Math.round(n));
    if (n < 10_000) return `${(n / 1000).toFixed(1).replace(/\.0$/, "")}k`;
    if (n < 1_000_000) return `${Math.round(n / 1000)}k`;
    return `${(n / 1e6).toFixed(1).replace(/\.0$/, "")}M`;
}

export interface Range {
    low: number;
    high: number;
}

// '12k–31k', or '~18k' when both ends read the same.
export function fmtRange(range: Range, fmt: (n: number) => string): string {
    const low = fmt(range.low);
    const high = fmt(range.high);
    return low === high ? `~${low}` : `${low}–${high}`;
}

// The currency is the one of the prices the user entered.
export function fmtMoney(n: number): string {
    if (n < 0.01) return n.toFixed(4);
    return n < 1 ? n.toFixed(3) : n.toFixed(2);
}

// Reply of /api/budget.
export interface Budget {
    judge_calls: { references: number; grades: number; summary: number; total: number };
    tokens: { input: Range; output: Range; total: Range };
    sent_chars: Range;
    leaves_machine: boolean;
    cost: Range | null;
}

// Four key figures of the budget block: one short value each, the range is the
// tooltip. `model` is the judge model the prices belong to, or null when the
// judge has no prices to set (it is not an api).
export function budgetFigures(budget: Budget, model: string | null): Figure[] {
    const { judge_calls: calls, tokens } = budget;
    const mid = (range: Range) => (range.low + range.high) / 2;
    const span = (range: Range, fmt: (n: number) => string) => `${fmt(range.low)}–${fmt(range.high)}`;

    let cost: Figure;
    if (budget.cost) {
        const dollars = (n: number) => `$${fmtMoney(n)}`;
        cost = {
            label: "cost",
            value: dollars(mid(budget.cost)),
            unit: "",
            caption: `${model} list price`,
            title: span(budget.cost, dollars),
        };
    } else {
        const caption = model === null ? "not priced" : "set the prices of the provider";
        cost = { label: "cost", value: "–", unit: "", caption };
    }
    return [
        {
            label: "judge calls",
            value: String(calls.total),
            unit: "",
            caption: `${calls.references} refs · ${calls.grades} grades · ${calls.summary} summary`,
        },
        {
            label: "tokens",
            value: `~${fmtCount(mid(tokens.total))}`,
            unit: "",
            caption: `in ~${fmtCount(mid(tokens.input))} · out ~${fmtCount(mid(tokens.output))}`,
            title: `${span(tokens.total, fmtCount)} tokens`,
        },
        cost,
        {
            label: "sent out",
            value: `${calls.grades} answers`,
            unit: "",
            caption: "graded blind, no names",
            title: `${span(budget.sent_chars, fmtCount)} characters`,
        },
    ];
}

export interface Route {
    from: string;
    via: string;
    to: string;
    secure: boolean;
    note: string;
}

// What the route of a judge needs to know about it.
export interface RouteInput {
    leaves: boolean; // its prompts reach another machine
    cloud: boolean; // a cloud model of an ollama: the prompts go to ollama.com
    private: boolean; // the address is on this machine or on a private network
    baseUrl: string;
}

// Where the data of a run goes. A judge whose data stays here has no route.
export function routeOf(
    judge: RouteInput | null,
    candidates: number,
    candidateLabel: string,
): Route | null {
    if (!judge || !judge.leaves) return null;
    const secure = judge.cloud ? true : isTls(judge.baseUrl);
    const scope = judge.private && !judge.cloud ? "network" : "internet";
    return {
        from: `candidates · ${candidates} · ${candidateLabel}`,
        via: "lmao · blind grading",
        to: judge.cloud ? "judge · ollama cloud" : `judge · ${hostOf(judge.baseUrl) || "api"}`,
        secure,
        note: `${scope} · ${secure ? "tls" : "no tls"}`,
    };
}

// Reply of POST /api/providers/<id>/test, see core/preflight.py.
export interface PreflightCheck {
    key: string;
    label: string;
    state: "done" | "error" | "skipped";
    detail: string;
    ms: number | null;
}

export interface PreflightReport {
    ok: boolean;
    checks: PreflightCheck[];
}

export function preflightMeta(check: PreflightCheck): string {
    const parts = [check.detail];
    if (check.ms !== null) parts.push(`${check.ms} ms`);
    return parts.filter(Boolean).join(" · ");
}

// How long the model list took: the latency shown in the topbar.
export function judgeLatency(report: PreflightReport | null): number | null {
    const check = report?.checks.find((c) => c.key === "models" && c.state === "done");
    return check?.ms ?? null;
}

// Reply of /api/preview.
export interface Preview {
    method: string;
    url: string;
    headers: Record<string, string>;
    body: unknown;
    curl: string;
    leaves_machine: boolean;
}

export function previewText(preview: Preview): string {
    const headers = Object.entries(preview.headers).map(([key, value]) => `${key}: ${value}`);
    return [
        `${preview.method} ${preview.url}`,
        ...headers,
        "",
        JSON.stringify(preview.body, null, 2),
    ].join("\n");
}
