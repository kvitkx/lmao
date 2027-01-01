"""Aggregation of graded answers and the model recommendation rule.

Pure module: no I/O and no model calls. The numbers and the recommendation are
computed here in Python; the judge only retells them.
"""

import math
import statistics
from collections.abc import Collection, Sequence
from typing import NamedTuple

from .prompts import CATEGORIES
from .settings import SCOPE_SCORING, scope_defaults

STATUS_OK = "ok"
STATUS_TRUNCATED = "truncated"
STATUS_GENERATION_ERROR = "generation_error"
STATUS_JUDGE_ERROR = "judge_error"


RULE_FASTEST_ABOVE_THRESHOLD = "fastest_above_threshold"
RULE_HIGHEST_MEDIAN = "highest_median"
RULE_NONE_GRADED = "none_graded"

CONFIDENCE_HIGH = "high"
CONFIDENCE_LOW = "low"

# Ollama counts a gigabyte as 10^9 bytes.
BYTES_PER_GB = 1e9


def memory_parts(stats: dict) -> tuple[float | None, float | None]:
    """Returns `(gpu_gb, cpu_gb)` for a model's memory footprint, or `(None, None)`."""
    total = stats.get("memory_bytes")
    if not total:
        return None, None
    total_gb = total / BYTES_PER_GB
    vram = stats.get("vram_bytes")
    if vram is None or vram >= total:
        return total_gb, 0.0
    vram_gb = vram / BYTES_PER_GB
    return vram_gb, max(0.0, total_gb - vram_gb)


def thresholds() -> dict:
    """The limits the aggregates are computed with.

    Saved in every run, so a reader of the results never has to copy them.

    Returns:
        dict: pass_min_score (a score at or above it passes), critical_below
            (a score below it is a critical fail), pass_rate (the share of
            passes a model needs to be recommended on speed, a fraction) and
            min_questions (fewer graded questions mean low confidence).
    """
    return scope_defaults(SCOPE_SCORING)


def _median(values: list, digits: int):
    values = [v for v in values if v is not None]
    return round(statistics.median(values), digits) if values else None


# Judges whose scores are this far apart disagree about an answer.
DISAGREEMENT_SPREAD = 20
# How a human score joins the scores of the judges.
HUMAN_OVERRIDE = "override"
HUMAN_EQUAL_JUDGE = "equal_judge"
HUMAN_MODES = (HUMAN_OVERRIDE, HUMAN_EQUAL_JUDGE)


class Verdict(NamedTuple):
    """What the grades of one answer add up to."""

    status: str | None  # "ok", STATUS_JUDGE_ERROR, or None without a grade
    score: float | None
    category: str | None
    disagreement: bool


def combine_grades(
    grades: Sequence,
    human_score: int | None = None,
    human_mode: str = HUMAN_OVERRIDE,
) -> Verdict:
    """What the judges and the human say about one answer.

    The score is the mean of the successful grades. A human score replaces that
    mean (`override`) or counts as one more grade (`equal_judge`). The
    disagreement covers the human score in both modes.

    Args:
        grades (Sequence): One per judge, with `status`, `score` and `category`.
        human_score (int, optional): None when no human graded the answer.
        human_mode (str): One of `HUMAN_MODES`.
    """
    ok = [g for g in grades if g["status"] != STATUS_JUDGE_ERROR]
    human = [] if human_score is None else [human_score]
    scores = [g["score"] for g in ok] + human
    if not scores:
        status = STATUS_JUDGE_ERROR if grades else None
        return Verdict(status, None, None, False)
    disagreement = max(scores) - min(scores) >= DISAGREEMENT_SPREAD
    counted = human if human and human_mode == HUMAN_OVERRIDE else scores
    mean = round(statistics.fmean(counted), 1)
    score = int(mean) if mean.is_integer() else mean
    if not human and len(ok) == 1:
        category = ok[0]["category"]
    else:
        whole = math.floor(mean)
        category = next(c.id for c in CATEGORIES if c.low <= whole <= c.high)
    return Verdict("ok", score, category, disagreement)


def _mean(values: list, digits: int):
    return round(statistics.fmean(values), digits) if values else None


def summarize_model(
    model: str,
    entries: list[dict],
    footprint: dict | None = None,
    limits: dict | None = None,
) -> dict:
    """Aggregates the answers of one model.

    Args:
        model (str): The model name.
        entries (list[dict]): One entry per question with the keys status,
            score (int or None), no_reference (bool), tps (tokens per second or
            None), cps (characters per second or None), time_sec (answer
            time without model loading, or None) and optionally tokens and
            chars (generated tokens and length of the cleaned answer).
            `gradeable` False keeps a failed generation out of the score: no
            judge or human could have graded the answer. `capped` False leaves
            the score of a truncated answer as it is: a human set it.
        footprint (dict, optional): size_bytes (on disk), memory_bytes and
            vram_bytes (while loaded). Missing values stay None.
        limits (dict, optional): Pass and critical limits in the form of
            `thresholds()`. Defaults to the constants of this module.

    Returns:
        dict: model, n (answers counted in the score), mean, median,
            pass_rate (fraction), fails, critical_fails, errors,
            judge_errors, n_no_reference, median_tps, median_cps,
            median_time_sec, avg_chars, tokens_per_pass (tokens spent per
            passed answer), score_per_gb, size_bytes, memory_bytes and
            vram_bytes.
    """
    limits = limits or thresholds()
    pass_min = limits["pass_min_score"]
    critical = limits["critical_below"]
    scores = []
    errors = judge_errors = n_no_reference = 0

    for entry in entries:
        status = entry["status"]
        if status == STATUS_GENERATION_ERROR:
            errors += 1
            if entry.get("gradeable", True):
                scores.append(0)
        elif status == STATUS_JUDGE_ERROR:
            judge_errors += 1
        elif entry["score"] is None:
            # Answered but not graded yet: a stopped run is saved like this.
            continue
        elif entry["no_reference"]:
            n_no_reference += 1
        elif status == STATUS_TRUNCATED and entry.get("capped", True):
            scores.append(min(entry["score"], pass_min - 1))
        else:
            scores.append(entry["score"])

    answered = [e for e in entries if e["status"] != STATUS_GENERATION_ERROR]
    n = len(scores)
    passed = sum(1 for score in scores if score >= pass_min)
    mean = _mean(scores, 1)

    footprint = footprint or {}
    size_bytes = footprint.get("size_bytes")
    chars = [e["chars"] for e in answered if e.get("chars") is not None]
    tokens = [e["tokens"] for e in answered if e.get("tokens") is not None]

    return {
        "model": model,
        "n": n,
        "mean": mean,
        "median": _median(scores, 1),
        "pass_rate": round(passed / n, 2) if n else None,
        "fails": sum(1 for s in scores if critical <= s < pass_min),
        "critical_fails": sum(1 for s in scores if s < critical),
        "errors": errors,
        "judge_errors": judge_errors,
        "n_no_reference": n_no_reference,
        "median_tps": _median([e["tps"] for e in answered if e["tps"] is not None], 2),
        "median_cps": _median([e["cps"] for e in answered if e["cps"] is not None], 2),
        "median_time_sec": _median([e["time_sec"] for e in answered], 2),
        "avg_chars": round(statistics.fmean(chars)) if chars else None,
        "tokens_per_pass": round(sum(tokens) / passed) if passed and tokens else None,
        "score_per_gb": (
            round(mean / (size_bytes / BYTES_PER_GB), 1)
            if mean is not None and size_bytes
            else None
        ),
        "size_bytes": size_bytes,
        "memory_bytes": footprint.get("memory_bytes"),
        "vram_bytes": footprint.get("vram_bytes"),
    }


def recommend(models: list[dict], limits: dict | None = None) -> dict:
    """Picks the model to recommend.

    Args:
        models (list[dict]): Results of `summarize_model` for every model.
        limits (dict, optional): As in `summarize_model`; `pass_rate` and
            `min_questions` are used here.

    Returns:
        dict: model (or None), rule and confidence.
    """
    limits = limits or thresholds()
    graded = [m for m in models if m["n"] > 0]
    if not graded:
        return {
            "model": None,
            "rule": RULE_NONE_GRADED,
            "confidence": CONFIDENCE_LOW,
        }

    qualified = [m for m in graded if m["pass_rate"] >= limits["pass_rate"]]
    if qualified:
        rule = RULE_FASTEST_ABOVE_THRESHOLD
        best = min(
            qualified,
            key=lambda m: (
                m["median_time_sec"]
                if m["median_time_sec"] is not None
                else float("inf"),
                -m["median"],
                m["model"],
            ),
        )
    else:
        rule = RULE_HIGHEST_MEDIAN
        best = min(
            graded,
            key=lambda m: (-m["median"], -m["pass_rate"], m["model"]),
        )

    confidence = (
        CONFIDENCE_LOW if best["n"] < limits["min_questions"] else CONFIDENCE_HIGH
    )
    return {"model": best["model"], "rule": rule, "confidence": confidence}


def summarize_rows(
    rows_by_label,
    labels: list,
    footprints: dict,
    limits: dict | None = None,
) -> list[dict]:
    """Per-model aggregates from `(label, rows)` pairs (or a dict)."""
    items = rows_by_label.items() if isinstance(rows_by_label, dict) else rows_by_label
    by_label = {
        label: summarize_model(label, rows, footprints[label], limits)
        for label, rows in items
    }
    return [
        by_label.get(label) or summarize_model(label, [], footprints[label], limits)
        for label in labels
    ]


def summarize_questions(
    questions: list,
    labels: list,
    footprints: dict,
    limits: dict | None = None,
    *,
    human_mode: str = HUMAN_OVERRIDE,
    gradeable: Collection[str] | None = None,
) -> list[dict]:
    """Per-model aggregates of the entries of a run's questions.

    Args:
        questions (list): Question dicts with `no_reference` and `results`, the
            entries of which carry model_name, status, score, tps, cps,
            time_sec, tokens and chars.
        labels (list): The models to summarize, in the order of the result.
        footprints (dict): Label to footprint (see `summarize_model`).
        limits (dict, optional): As in `summarize_model`.
        human_mode (str): How the `human_score` of an entry counts.
        gradeable (Collection, optional): The ids of the questions whose answers
            can be graded. None means all of them.

    Returns:
        list[dict]: One `summarize_model` result per label.
    """
    entries = {label: [] for label in labels}
    for question in questions:
        for entry in question["results"]:
            entries[entry["model_name"]].append(
                {
                    "status": entry["status"],
                    "score": entry["score"],
                    "no_reference": question["no_reference"]
                    and entry.get("human_score") is None,
                    "capped": human_mode != HUMAN_OVERRIDE
                    or entry.get("human_score") is None,
                    "gradeable": gradeable is None or question["id"] in gradeable,
                    "tps": entry["tps"],
                    "cps": entry["cps"],
                    "time_sec": entry["time_sec"],
                    "tokens": entry["tokens"],
                    "chars": entry["chars"],
                }
            )
    return summarize_rows(entries, labels, footprints, limits)
