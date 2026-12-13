// The rest of the overview tab: the small charts of "04 details", the answers
// by category, the hardest questions and how the run was made. Pure: no DOM,
// no Alpine.

import type {
    ApiResults,
    Entry,
    ModelInfo,
    ModelStats,
    Params,
    ProviderInfo,
    Question,
    Thresholds,
} from "../types/results.js";
import { domId } from "./names.ts";
import {
    CATEGORY_LABELS,
    CATEGORY_ORDER,
    median,
    niceStep,
    numeric,
    quantile,
    questionLabel,
    round1,
} from "./report.ts";
import { totalSteps } from "./run.ts";
import type { Rank } from "./overview.ts";

const GB = 1e9;

export interface Who {
    model: string;
    short: string;
    rank: Rank;
}

interface Item extends Who {
    stats: ModelStats;
}

// The models in rank order: every panel lists them the same way.
function itemsOf(
    models: ModelStats[],
    display: (model: string) => string,
    ranks: Map<string, Rank>,
): Item[] {
    return models
        .map((stats) => ({
            model: stats.model,
            short: display(stats.model),
            rank: ranks.get(stats.model) as Rank,
            stats,
        }))
        .sort((a, b) => a.rank.rank - b.rank.rank);
}

const who = (item: Item): Who => ({ model: item.model, short: item.short, rank: item.rank });

// --- bars: score per GB, tokens per correct answer ----------------------------

export interface Bar extends Who {
    width: number; // % of the track
    text: string;
    best: boolean;
}

export interface BarChart {
    bars: Bar[];
    medianLeft: number | null; // where the dashed median line stands, % of the track
    medianText: string;
}

interface BarSpec {
    pick: (stats: ModelStats) => number | null;
    lowerIsBetter: boolean;
    format: (value: number) => string;
    axisCut: boolean; // a lone outlier is cut so that it does not flatten the others
}

function buildBars(items: Item[], spec: BarSpec): BarChart {
    const values = items.map((item) => numeric(spec.pick(item.stats)));
    const present = values.filter((v): v is number => v !== null);
    const empty = (item: Item): Bar => ({ ...who(item), width: 0, text: "–", best: false });
    if (!present.length) return { bars: items.map(empty), medianLeft: null, medianText: "" };

    const sorted = [...present].sort((a, b) => b - a);
    const cut = spec.axisCut && sorted.length > 1 && sorted[0] > 2 * sorted[1];
    const cap = cut ? sorted[1] * 1.05 : sorted[0];
    const best = spec.lowerIsBetter ? Math.min(...present) : Math.max(...present);
    const mid = median(present) as number;
    const share = (v: number) => (cap > 0 ? (100 * Math.min(v, cap)) / cap : 0);

    const bars = items.map((item, i): Bar => {
        const value = values[i];
        if (value === null) return empty(item);
        const parts = [spec.format(value)];
        if (value === best) parts.push("best");
        if (cut && value > cap) parts.push("axis cut");
        return { ...who(item), width: share(value), text: parts.join(" · "), best: value === best };
    });
    return { bars, medianLeft: share(mid), medianText: spec.format(mid) };
}

// --- memory -------------------------------------------------------------------

export interface MemoryBar extends Who {
    width: number; // % of the longest bar
    gpu: number; // % of the bar that is in VRAM, the rest is CPU RAM
    text: string;
}

function buildMemory(items: Item[]): MemoryBar[] {
    const totals = items.map((item) => numeric(item.stats.memory_bytes));
    const max = Math.max(0, ...totals.map((t) => t ?? 0));

    return items.map((item, i): MemoryBar => {
        const total = totals[i];
        if (total === null || total <= 0 || max <= 0) {
            return { ...who(item), width: 0, gpu: 100, text: "–" };
        }
        const vram = numeric(item.stats.vram_bytes);
        const spills = vram !== null && vram < total;
        const gpu = spills ? (100 * vram) / total : 100;
        return {
            ...who(item),
            width: (100 * total) / max,
            gpu,
            text: `${(total / GB).toFixed(1)} GB${spills ? ` · ${Math.round(gpu)}% GPU` : ""}`,
        };
    });
}

// --- tokens against characters ------------------------------------------------

export interface Tick {
    text: string;
    pos: number; // % along the axis
}

export interface ScatterPoint extends Who {
    left: number;
    bottom: number;
    title: string;
}

// A line of constant chars per token, from the origin to the edge of the plot.
export interface Ray {
    label: string;
    title: string; // the model on it
    x2: number; // % of the width where it ends
    y2: number; // % of the height where it ends
    edge: "right" | "top"; // the edge of the plot it ends on
}

export interface Scatter {
    points: ScatterPoint[];
    xTicks: Tick[];
    yTicks: Tick[];
    rays: Ray[]; // the fewest and the most characters per token
    missing: string[];
}

// Round ticks (1 / 2 / 5 x 10^n) up to a maximum a little above the data.
function axis(max: number): { max: number; ticks: Tick[] } {
    const span = max > 0 ? max * 1.05 : 1;
    const step = niceStep(span, 4);
    const count = Math.max(1, Math.ceil(span / step));
    const top = step * count;
    const digits = step < 1 ? 1 : 0;
    return {
        max: top,
        ticks: Array.from({ length: count + 1 }, (_, i) => ({
            text: (i * step).toFixed(digits),
            pos: (100 * i * step) / top,
        })),
    };
}

// Where the ray of k chars per token meets the edge of the plot.
function rayTo(k: number, label: string, title: string, xMax: number, yMax: number): Ray {
    if (k * xMax <= yMax) {
        return { label, title, x2: 100, y2: (100 * k * xMax) / yMax, edge: "right" };
    }
    return { label, title, x2: (100 * yMax) / k / xMax, y2: 100, edge: "top" };
}

function buildScatter(items: Item[]): Scatter {
    const plotted = items.filter(
        (item) => numeric(item.stats.median_tps) !== null && numeric(item.stats.median_cps) !== null,
    );
    const plottedSet = new Set(plotted);
    const missing = items.filter((item) => !plottedSet.has(item)).map((item) => item.short);
    if (!plotted.length) return { points: [], xTicks: [], yTicks: [], rays: [], missing };

    const tps = (item: Item) => item.stats.median_tps as number;
    const cps = (item: Item) => item.stats.median_cps as number;
    const x = axis(Math.max(...plotted.map(tps)));
    const y = axis(Math.max(...plotted.map(cps)));

    // The tokenizers that need the fewest and the most characters per token.
    const ratios = plotted
        .filter((item) => tps(item) > 0)
        .map((item) => ({ item, k: cps(item) / tps(item) }))
        .sort((a, b) => a.k - b.k);
    const rays: Ray[] = [];
    if (ratios.length) {
        const lowest = ratios[0];
        const highest = ratios[ratios.length - 1];
        const text = (r: { k: number }) => r.k.toFixed(1);
        if (text(lowest) === text(highest)) {
            const label = `${text(lowest)} chars/token`;
            rays.push(rayTo(lowest.k, label, lowest.item.short, x.max, y.max));
        } else {
            const low = `min ${text(lowest)} chars/token`;
            const high = `max ${text(highest)} chars/token`;
            rays.push(rayTo(lowest.k, low, lowest.item.short, x.max, y.max));
            rays.push(rayTo(highest.k, high, highest.item.short, x.max, y.max));
        }
    }

    return {
        points: plotted.map((item) => ({
            ...who(item),
            left: (100 * tps(item)) / x.max,
            bottom: (100 * cps(item)) / y.max,
            title: `${item.short}: ${round1(tps(item))} t/s · ${round1(cps(item))} c/s`,
        })),
        xTicks: x.ticks,
        yTicks: y.ticks,
        rays,
        missing,
    };
}

// --- answers by category ------------------------------------------------------

export interface Segment {
    label: string;
    count: number;
    pct: number;
    cls: string;
}

export interface CategoryBar extends Who {
    segments: Segment[];
    passText: string;
}

export interface Categories {
    bars: CategoryBar[];
    legend: { label: string; cls: string }[];
    threshold: number; // the pass-rate threshold of the recommendation, in %
}

// perfect .. garbage, light to dark; what is not a category comes after them.
const SHADES = ["bg-fg", "bg-fg/65", "bg-fg/40", "bg-fg/20", "bg-fg/8"];
const BASE_LABELS = CATEGORY_ORDER.map((id) => CATEGORY_LABELS[id]);
const ALL_LABELS = [...BASE_LABELS, "uncategorised", "truncated", "generation error"];

function segmentClass(label: string): string {
    const index = BASE_LABELS.indexOf(label);
    if (index >= 0) return SHADES[index];
    if (label === "truncated") return "border border-fg-muted";
    if (label === "generation error") return "bg-warn";
    return "bg-line";
}

// What an answer counts as, the way core/scoring.py counts it: a generation
// error is a 0, a judge error and an answer to a question without a reference
// are left out (null), a truncated answer cannot pass.
function bucketOf(question: Question, entry: Entry): string | null {
    if (entry.status === "generation_error") return "generation error";
    if (entry.status === "judge_error" || question.no_reference) return null;
    if (entry.status === "truncated") return "truncated";
    return (entry.category && CATEGORY_LABELS[entry.category]) || "uncategorised";
}

// Entries grouped by model name in one pass: the panels below read them per
// model, so rescanning every question for every model is quadratic.
function groupByModel(questions: Question[]): Map<string, { question: Question; entry: Entry }[]> {
    const grouped = new Map<string, { question: Question; entry: Entry }[]>();
    for (const question of questions) {
        for (const entry of question.results || []) {
            const list = grouped.get(entry.model_name);
            if (list) list.push({ question, entry });
            else grouped.set(entry.model_name, [{ question, entry }]);
        }
    }
    return grouped;
}

// The bar and the pass number come from the same answers, so they agree.
function buildCategories(
    items: Item[],
    grouped: Map<string, { question: Question; entry: Entry }[]>,
    thresholds: Thresholds,
): Categories {
    const used = new Set<string>();
    const bars = items.map((item): CategoryBar => {
        const counts = new Map<string, number>();
        let n = 0;
        let passed = 0;
        for (const { question, entry } of grouped.get(item.model) ?? []) {
            const label = bucketOf(question, entry);
            if (label === null) continue;
            n += 1;
            counts.set(label, (counts.get(label) ?? 0) + 1);
            if (label === CATEGORY_LABELS.perfect || label === CATEGORY_LABELS.acceptable) {
                passed += 1;
            }
        }
        const segments = ALL_LABELS.filter((label) => counts.has(label)).map((label) => {
            used.add(label);
            const count = counts.get(label) as number;
            return { label, count, pct: (100 * count) / n, cls: segmentClass(label) };
        });
        return {
            ...who(item),
            segments,
            passText: n ? `${Math.round((100 * passed) / n)}% pass` : "–",
        };
    });
    return {
        bars,
        legend: ALL_LABELS.filter((label) => BASE_LABELS.includes(label) || used.has(label)).map(
            (label) => ({ label, cls: segmentClass(label) }),
        ),
        threshold: Math.round(100 * thresholds.pass_rate),
    };
}

// --- score distribution -------------------------------------------------------

// One column per model, in rank order. The line is the 25th to the 75th
// percentile, not min to max: on a discrete scale almost every model has a 0
// and a 100 somewhere, so min-max lines would all look the same. The extremes
// stay in the tooltip.
export interface SpreadPoint extends Who {
    left: number; // % of the width: the centre of the model's column
    low: number; // 25th percentile, a score 0..100
    high: number; // 75th percentile
    median: number;
    mean: number;
    min: number;
    max: number;
    title: string;
}

export interface Spread {
    points: SpreadPoint[];
    yTicks: Tick[]; // fixed 0..100, so runs stay comparable
    missing: string[]; // models without a counted answer
    label: string;
}

const SPREAD_TICKS = [0, 25, 50, 75, 100];

// The scores of one model, counted the way core/scoring.py counts them.
function scoresOfModel(
    grouped: Map<string, { question: Question; entry: Entry }[]>,
    model: string,
    passMin: number,
): number[] {
    const scores: number[] = [];
    for (const { question, entry } of grouped.get(model) ?? []) {
        const score = scoreOf(question, entry, passMin);
        if (score !== null) scores.push(score);
    }
    return scores;
}

function buildSpread(
    items: Item[],
    grouped: Map<string, { question: Question; entry: Entry }[]>,
    passMin: number,
): Spread {
    const points: SpreadPoint[] = [];
    const missing: string[] = [];

    items.forEach((item, i) => {
        const scores = scoresOfModel(grouped, item.model, passMin);
        if (!scores.length) {
            missing.push(item.short);
            return;
        }
        const at = (p: number) => quantile(scores, p) as number;
        const low = at(0.25);
        const high = at(0.75);
        const mid = at(0.5);
        const mean = scores.reduce((sum, s) => sum + s, 0) / scores.length;
        const min = Math.min(...scores);
        const max = Math.max(...scores);
        points.push({
            ...who(item),
            left: (100 * (i + 0.5)) / items.length,
            low,
            high,
            median: mid,
            mean,
            min,
            max,
            title:
                `${item.short}: p25–p75 ${round1(low)}–${round1(high)} · median ${round1(mid)}` +
                ` · mean ${round1(mean)} · min ${min} · max ${max} · ${scores.length} answers`,
        });
    });

    return {
        points,
        yTicks: SPREAD_TICKS.map((v) => ({ text: String(v), pos: v })),
        missing,
        label: `score distribution of ${points.length} models: a line from the 25th to the 75th percentile, a tick for the median and a square for the mean.`,
    };
}

// --- all the panels -----------------------------------------------------------

export interface Details {
    scoreGb: BarChart;
    tokPass: BarChart;
    size: BarChart;
    memory: MemoryBar[];
    scatter: Scatter;
    spread: Spread;
    categories: Categories;
}

export function buildDetails(
    models: ModelStats[],
    display: (model: string) => string,
    ranks: Map<string, Rank>,
    questions: Question[],
    thresholds: Thresholds,
): Details {
    const items = itemsOf(models, display, ranks);
    const grouped = groupByModel(questions);
    return {
        scoreGb: buildBars(items, {
            pick: (s) => s.score_per_gb,
            lowerIsBetter: false,
            format: (v) => v.toFixed(1),
            axisCut: false,
        }),
        tokPass: buildBars(items, {
            pick: (s) => s.tokens_per_pass,
            lowerIsBetter: true,
            format: (v) => String(Math.round(v)),
            axisCut: true,
        }),
        size: buildBars(items, {
            pick: (s) => {
                const bytes = numeric(s.size_bytes);
                return bytes === null ? null : bytes / GB;
            },
            lowerIsBetter: true,
            format: (v) => v.toFixed(1),
            axisCut: false,
        }),
        memory: buildMemory(items),
        scatter: buildScatter(items),
        spread: buildSpread(items, grouped, thresholds.pass_min_score),
        categories: buildCategories(items, grouped, thresholds),
    };
}

// --- hardest questions --------------------------------------------------------

export interface HardRow {
    id: string;
    anchor: string; // the question's card in the answers tab
    label: string;
    mean: number;
    min: number;
    max: number;
    passed: string; // '2/10'
    best: Who | null;
}

// The score of an answer as core/scoring.py counts it: a generation error is 0,
// a judge error and a question without a reference are left out, a truncated
// answer cannot pass.
function scoreOf(question: Question, entry: Entry, passMin: number): number | null {
    if (entry.status === "generation_error") return 0;
    if (entry.status === "judge_error" || question.no_reference) return null;
    if (typeof entry.score !== "number") return null;
    return entry.status === "truncated" ? Math.min(entry.score, passMin - 1) : entry.score;
}

// The questions with the lowest mean score across models (rounded).
export function buildHardest(
    questions: Question[],
    display: (model: string) => string,
    ranks: Map<string, Rank>,
    thresholds: Thresholds,
    limit = 5,
): HardRow[] {
    const rankOf = (model: string) => ranks.get(model)?.rank ?? Infinity;
    const rows: { row: HardRow; mean: number; order: number }[] = [];

    questions.forEach((question, order) => {
        const scored = (question.results || [])
            .map((entry) => ({ entry, score: scoreOf(question, entry, thresholds.pass_min_score) }))
            .filter((s): s is { entry: Entry; score: number } => s.score !== null);
        if (!scored.length) return;

        const scores = scored.map((s) => s.score);
        const mean = scores.reduce((sum, s) => sum + s, 0) / scores.length;
        const top = [...scored].sort(
            (a, b) => b.score - a.score || rankOf(a.entry.model_name) - rankOf(b.entry.model_name),
        )[0];
        const topRank = ranks.get(top.entry.model_name);

        rows.push({
            mean,
            order,
            row: {
                id: question.id,
                anchor: domId("question", question.id),
                label: questionLabel(question),
                mean: Math.round(mean),
                min: Math.min(...scores),
                max: Math.max(...scores),
                passed: `${scores.filter((s) => s >= thresholds.pass_min_score).length}/${scores.length}`,
                best: topRank
                    ? { model: top.entry.model_name, short: display(top.entry.model_name), rank: topRank }
                    : null,
            },
        });
    });

    return rows
        .sort((a, b) => a.mean - b.mean || a.order - b.order)
        .slice(0, limit)
        .map((r) => r.row);
}

// --- how the run was made -----------------------------------------------------

const stamp = (iso: string) => iso.replace("T", " ").slice(0, 16);

function duration(seconds: number): string {
    if (seconds < 60) return `${Math.round(seconds)} s`;
    const minutes = Math.round(seconds / 60);
    if (minutes < 60) return `${minutes} min`;
    return `${Math.floor(minutes / 60)} h ${minutes % 60} min`;
}

const plural = (n: number, word: string) => `${n} ${word}${n === 1 ? "" : "s"}`;

const KIND_LABELS: Record<string, string> = {
    ollama: "ollama",
    llama_cpp: "llama.cpp",
    openai_compat: "openai-compatible api",
};

// Ollama names its cloud models like this. The run saves no flag for them, only
// the model name.
const CLOUD_MODEL = /[:-]cloud$/i;

// Where the judge ran: its provider, and `cloud` for a cloud model of an ollama.
function judgeWhere(data: ApiResults): string {
    const provider = (data.run.providers ?? []).find((p) => p.id === data.judge_provider);
    const cloud = provider?.kind === "ollama" && CLOUD_MODEL.test(data.judge_model);
    const name = provider?.id ?? data.judge_provider;
    return cloud ? `${name} · cloud` : name;
}

// What a provider is, in words: the engine and its version when the run found
// them out, otherwise the kind the project declares.
function backendText(provider: ProviderInfo): string {
    const name = provider.runtime.name ?? KIND_LABELS[provider.kind] ?? provider.kind;
    return provider.runtime.version ? `${name} ${provider.runtime.version}` : name;
}

// 'backend ollama 0.21.0', or 'backends ollama 0.21.0 + openai-compatible api'.
function backends(providers: ProviderInfo[]): string {
    const names = [...new Set(providers.map(backendText))];
    if (!names.length) return "";
    return `${names.length === 1 ? "backend" : "backends"} ${names.join(" + ")}`;
}

// The known parameters first, in this order; every other key after them, so a
// new parameter shows up here without an edit.
const PARAM_ORDER = [
    "temperature",
    "seed",
    "top_p",
    "top_k",
    "context_length",
    "max_output_tokens",
    "think",
];

function paramsText(params: Params): string {
    const rank = (key: string) => {
        const index = PARAM_ORDER.indexOf(key);
        return index < 0 ? PARAM_ORDER.length : index;
    };
    return Object.keys(params)
        .sort((a, b) => rank(a) - rank(b) || a.localeCompare(b))
        .map((key) => `${key} ${params[key]}`)
        .join(" · ");
}

function candidateParams(candidates: Record<string, Params>): string {
    const all = Object.values(candidates);
    const texts = new Set(all.map(paramsText));
    if (!texts.size) return "";
    if (texts.size > 1) return "parameters differ between candidates";
    const first = all[0];
    const defaults =
        !("temperature" in first) && !("seed" in first)
            ? "temperature and seed are model defaults"
            : "";
    return [defaults, paramsText(first)].filter(Boolean).join(" · ");
}

// Up to two lines: the facts of the run, and the generation parameters the
// project set.
export function buildRunLines(data: ApiResults): string[] {
    const info = data.run;
    const candidates = data.summary?.models?.length ?? 0;
    const questions = data.questions_results?.length ?? 0;
    const parts: string[] = [];

    if (info.started_at) parts.push(`started ${stamp(info.started_at)}`);
    if (data.finished_at) {
        const sameDay = info.started_at?.slice(0, 10) === data.finished_at.slice(0, 10);
        parts.push(`finished ${sameDay ? data.finished_at.slice(11, 16) : stamp(data.finished_at)}`);
    }
    if (info.started_at && data.finished_at) {
        const took = (Date.parse(data.finished_at) - Date.parse(info.started_at)) / 1000;
        if (Number.isFinite(took) && took >= 0) parts.push(`took ${duration(took)}`);
    }
    const backend = backends(info.providers ?? []);
    if (backend) parts.push(backend);
    if (info.lmao_version) parts.push(`lmao v${info.lmao_version}`);
    if (data.judge_model) parts.push(`judge ${data.judge_model} (${judgeWhere(data)})`);
    parts.push(plural(candidates, "candidate"));
    parts.push(plural(questions, "question"));
    parts.push(plural(totalSteps(questions, candidates), "step"));

    const lines = [parts.join(" · ")];
    const candidateText = candidateParams(data.settings.candidates);
    const judgeText = paramsText(data.settings.judge);
    const settings = [
        candidateText && `candidates: ${candidateText}`,
        judgeText && `judge: ${judgeText}`,
    ].filter(Boolean);
    if (settings.length) lines.push(settings.join(" | "));
    return lines;
}

export interface RunModelRow {
    model: string;
    short: string;
    provider: string;
    quantization: string;
    size: string; // GB on disk
    context: string; // the window the server ran the model with
}

// What the servers said about the models of the run. A table only when it adds
// to the models table: a quantization or a context window (llama.cpp tells
// both, ollama neither).
export function buildRunModels(
    models: ModelInfo[],
    display: (model: string) => string,
): RunModelRow[] {
    if (!models.some((m) => m.quantization !== null || m.n_ctx !== null)) return [];
    return models.map((m) => ({
        model: m.model,
        short: display(m.model),
        provider: m.provider,
        quantization: m.quantization ?? "–",
        size: m.size_bytes === null ? "–" : (m.size_bytes / GB).toFixed(1),
        context: m.n_ctx === null ? "–" : String(m.n_ctx),
    }));
}
