// Shape of /api/results/<id> (schema_version 9): the snapshot of a run store.
// Written by core/snapshot.py (build_snapshot), read by frontend/report.ts.
// Keep it in step with FORMAT_VERSION in core/store.py.

export type Category =
    | "perfect"
    | "acceptable"
    | "instruction_violation"
    | "broken_logic"
    | "garbage";

export type Status = "ok" | "truncated" | "generation_error" | "judge_error";
export type ReferenceSource = "generated" | "provided" | "none" | "off";
export type Mode = "local" | "cloud";
export type RunStatus =
    | "running"
    | "awaiting_review"
    | "completed"
    | "stopped"
    | "error";
export type ProviderKind = "ollama" | "llama_cpp" | "openai_compat";
export type Exposure = "loopback" | "host" | "network";
export type ErrorKind = "unload_failed";
export type Confidence = "high" | "low";
export type RecommendationRule =
    | "fastest_above_threshold"
    | "highest_median"
    | "none_graded";

/** What one judge said about an answer. A failed grade has `error` and no score. */
export interface Judgment {
    judge: string;
    judge_provider: string;
    judge_model: string;
    status: "ok" | "judge_error";
    category: string | null;
    score: number | null;
    comment: string;
    error: string | null;
}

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
    /** The judges of the score: the provider id of the first one and the models
     *  of all of them. Null until graded. */
    judge_provider: string | null;
    judge_model: string | null;
    /** The scores of the judges and the human are at least 20 apart. */
    disagreement: boolean;
    /** The score of the blind human review, if the answer got one. */
    human_score: number | null;
    /** One grade per judge that graded the answer. */
    judgments: Judgment[];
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
    /** Where the provider was reachable; null when the run did not record it. */
    exposure: Exposure | null;
    /** The kind can free the memory of a model on request. */
    can_unload: boolean;
    /** What the run found out: the engine and its server version. */
    runtime: { name: string | null; version: string | null };
}

/** What is known about a model that took part: only what the server told. */
export interface ModelInfo {
    provider: string;
    model: string;
    digest: string | null;
    quantization: string | null;
    size_bytes: number | null;
    memory_bytes: number | null;
    vram_bytes: number | null;
    /** The context window the server ran the model with. */
    n_ctx: number | null;
}

/** How a run was made. */
export interface RunInfo {
    started_at: string;
    lmao_version: string | null;
    /** What was wrong with the way the servers were set up; the run went on. */
    warnings: string[];
    /** The machines that made calls, in the order of their first call. */
    hosts: string[];
    providers: ProviderInfo[];
    models: ModelInfo[];
}

/** The parameters the calls were made with, resolved from the project. */
export interface Settings {
    judge: Params;
    /** By candidate label. */
    candidates: Record<string, Params>;
}

/** The snapshot of a run store. */
export interface Results {
    schema_version: 9;
    /** Every judge of the run. Empty for a run that only measures speed. */
    judges: { id: string; provider: string; model: string }[];
    /** The ids of the judges with a role. Null turns the role off. */
    reference_judge: string | null;
    summary_judge: string | null;
    task_id: string;
    judge_model: string;
    /** The id of the provider that served the judge. */
    judge_provider: string;
    mode: Mode;
    judge_is_candidate: boolean;
    /** The human control sample, its questions and how far the review is. */
    human: {
        percent: number;
        mode: "override" | "equal_judge";
        question_ids: string[];
        total: number;
        graded: number;
        skipped: number;
        pending: number;
    } | null;
    /** "running" in a saved run means the server died mid-run: treat it as stopped. */
    status: RunStatus;
    error: string | null;
    error_kind: ErrorKind | null;
    progress: { done: number; total: number };
    /** The labels of the candidates. */
    candidates: string[];
    /** The ids of the candidates, in the same order. */
    candidate_ids: string[];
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
