// Shape of /api/results/<id> (schema_version 6): the snapshot of a run store.
// Written by core/store.py (Store.snapshot), read by frontend/report.ts.
// Keep it in step with FORMAT_VERSION in core/store.py.

export type Category =
    | "perfect"
    | "acceptable"
    | "instruction_violation"
    | "broken_logic"
    | "garbage";

export type Status = "ok" | "truncated" | "generation_error" | "judge_error";
export type ReferenceSource = "generated" | "provided" | "none";
export type Mode = "local" | "cloud";
export type RunStatus = "running" | "completed" | "stopped" | "error";
export type JudgeProvider = "ollama" | "ollama_cloud" | "openai";
export type ProviderKind = "ollama" | "ollama_cloud" | "openai_compat";
export type Confidence = "high" | "low";
export type RecommendationRule =
    | "fastest_above_threshold"
    | "highest_median"
    | "none_graded";

/** One answer of one model to one question, with its grade and timings. */
export interface Entry {
    /** The label of the candidate. */
    model_name: string;
    candidate_id: string;
    /** Id of the provider (in the project) that served the answer. */
    provider: string;
    answer_id: string;
    answer: string;
    status: Status;
    category: Category | null;
    score: number | null;
    comment: string;
    truncated: boolean;
    done_reason: string;
    error: string | null;
    /** Tokens per second. */
    tps: number | null;
    /** Characters of the cleaned answer per second. */
    cps: number | null;
    /** Answer time without model loading, seconds. */
    time_sec: number | null;
    /** Generated tokens. */
    tokens: number | null;
    /** Length of the cleaned answer in characters. */
    chars: number | null;
    /** Raw timings of the answer call, seconds. */
    load_time_sec: number | null;
    eval_time_sec: number | null;
    total_time_sec: number | null;
    /** The judge of the grade: its provider id and model. Null until graded. */
    judge_provider: string | null;
    judge_model: string | null;
}

export interface Reference {
    text: string | null;
    source: ReferenceSource;
}

export interface Question {
    id: string;
    tag: string;
    question: string;
    specific_rationale: string;
    reference: Reference;
    no_reference: boolean;
    results: Entry[];
}

/** Aggregates of one model, computed in core/scoring.py. */
export interface ModelStats {
    model: string;
    /** Answers counted in the score. */
    n: number;
    mean: number | null;
    median: number | null;
    /** Fraction, 0..1. */
    pass_rate: number | null;
    fails: number;
    critical_fails: number;
    errors: number;
    judge_errors: number;
    n_no_reference: number;
    median_tps: number | null;
    median_cps: number | null;
    median_time_sec: number | null;
    /** Average answer length in characters. */
    avg_chars: number | null;
    /** Generated tokens spent per passed answer; null without a pass. */
    tokens_per_pass: number | null;
    /** Mean score per GB (10^9 bytes) on disk; null for cloud models. */
    score_per_gb: number | null;
    /** Size on disk in bytes; null for cloud models. */
    size_bytes: number | null;
    /** Memory taken while loaded, bytes; null when it was not measured. */
    memory_bytes: number | null;
    /** Part of memory_bytes in VRAM; the rest is RAM (offload). */
    vram_bytes: number | null;
}

export interface Recommendation {
    model: string | null;
    rule: RecommendationRule;
    confidence: Confidence;
}

export interface Summary {
    models: ModelStats[];
    recommendation: Recommendation;
    text: string;
}

/** The limits the aggregates were computed with (the `scoring` of the project). */
export interface Thresholds {
    /** A score at or above it passes. */
    pass_min_score: number;
    /** A score below it is a critical fail. */
    critical_below: number;
    /** Share of passes needed to be recommended on speed, a fraction 0..1. */
    pass_rate: number;
    /** Fewer graded questions than this give a low-confidence recommendation. */
    min_questions: number;
}

/** Generation parameters by their neutral names (core/project.py). */
export type Params = Record<string, number | boolean>;

/** A place where models run, and the engine behind it. */
export interface ProviderInfo {
    id: string;
    /** What the project declares. */
    kind: ProviderKind;
    /** What the run found out: the engine and its server version. */
    runtime: { name: string | null; version: string | null };
}

/** How a run was made. */
export interface RunInfo {
    started_at: string;
    lmao_version: string | null;
    providers: ProviderInfo[];
}

/** The parameters the calls were made with, resolved from the project. */
export interface Settings {
    judge: Params;
    /** By candidate label. */
    candidates: Record<string, Params>;
}

/** The snapshot of a run store. */
export interface Results {
    schema_version: 6;
    task_id: string;
    judge_model: string;
    /** Where the judge ran. `mode` is "cloud" for every value but "ollama". */
    judge_provider: JudgeProvider;
    mode: Mode;
    judge_is_candidate: boolean;
    /** "running" in a saved run means the server died mid-run: treat it as stopped. */
    status: RunStatus;
    error: string | null;
    progress: { done: number; total: number };
    /** The labels of the candidates. */
    candidates: string[];
    base_rationale: string;
    /** How the summary was counted. */
    thresholds: Thresholds;
    /** null while the run is in progress. */
    finished_at: string | null;
    run: RunInfo;
    settings: Settings;
    questions_results: Question[];
    summary: Summary;
}

/** Totals of the calls of one model; times in seconds. */
export interface ModelMetrics {
    total_time_sec: number;
    load_time_sec: number;
    eval_time_sec: number;
    tokens_generated: number;
    tokens_per_second: number;
}

/** Body of GET /api/results/<task_id>. */
export interface ApiResults extends Results {
    metrics: Record<string, ModelMetrics>;
}
