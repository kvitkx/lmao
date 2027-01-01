"""
Unit tests for the aggregation and recommendation rules.
"""

import pytest

from core.prompts import CATEGORIES
from core.scoring import (
    CONFIDENCE_HIGH,
    CONFIDENCE_LOW,
    RULE_FASTEST_ABOVE_THRESHOLD,
    RULE_HIGHEST_MEDIAN,
    RULE_NONE_GRADED,
    STATUS_GENERATION_ERROR,
    STATUS_JUDGE_ERROR,
    STATUS_OK,
    STATUS_TRUNCATED,
    combine_grades,
    recommend,
    summarize_model,
    summarize_questions,
    thresholds,
)
from core.settings import SCOPE_SCORING, default_of

PASS_MIN_SCORE = default_of(SCOPE_SCORING, "pass_min_score")
CRITICAL_BELOW = default_of(SCOPE_SCORING, "critical_below")
PASS_RATE_THRESHOLD = default_of(SCOPE_SCORING, "pass_rate")
MIN_QUESTIONS = default_of(SCOPE_SCORING, "min_questions")


def _entry(
    status=STATUS_OK,
    score=80,
    no_reference=False,
    tps=50.0,
    cps=250.0,
    time_sec=2.0,
    tokens=None,
    chars=None,
):
    return {
        "status": status,
        "score": score,
        "no_reference": no_reference,
        "tps": tps,
        "cps": cps,
        "time_sec": time_sec,
        "tokens": tokens,
        "chars": chars,
    }


def _scored(*scores):
    return [_entry(score=score) for score in scores]


def _stats(model, n=MIN_QUESTIONS, median=80, pass_rate=1.0, time_sec=2.0):
    return {
        "model": model,
        "n": n,
        "median": median,
        "pass_rate": pass_rate,
        "median_time_sec": time_sec,
    }


# --- thresholds -------------------------------------------------------------


def test_thresholds_match_the_rubric():
    low = {category.id: category.low for category in CATEGORIES}

    assert PASS_MIN_SCORE == low["acceptable"]
    assert CRITICAL_BELOW == low["instruction_violation"]


# --- summarize_model --------------------------------------------------------


def test_summarize_counts_buckets_median_and_pass_rate():
    result = summarize_model("m", _scored(95, 75, 55, 30))

    assert result["n"] == 4
    assert result["median"] == 65
    assert result["pass_rate"] == 0.5
    assert result["fails"] == 1
    assert result["critical_fails"] == 1


def test_summarize_reports_the_mean_next_to_the_median():
    result = summarize_model("m", _scored(90, 80, 100, 20))

    assert result["mean"] == 72.5
    assert result["median"] == 85


def test_generation_error_pulls_the_mean_down():
    entries = [_entry(score=90), _entry(status=STATUS_GENERATION_ERROR, score=None)]

    assert summarize_model("m", entries)["mean"] == 45


@pytest.mark.parametrize(
    "score, pass_rate, fails, critical",
    [(70, 1.0, 0, 0), (69, 0.0, 1, 0), (40, 0.0, 1, 0), (39, 0.0, 0, 1)],
)
def test_summarize_bucket_boundaries(score, pass_rate, fails, critical):
    result = summarize_model("m", _scored(score))

    assert result["pass_rate"] == pass_rate
    assert result["fails"] == fails
    assert result["critical_fails"] == critical


def test_generation_error_counts_as_zero_and_is_not_timed():
    entries = [
        _entry(score=90, tps=40.0, time_sec=4.0),
        _entry(status=STATUS_GENERATION_ERROR, score=None, tps=None, time_sec=None),
    ]

    result = summarize_model("m", entries)

    assert result["n"] == 2
    assert result["median"] == 45
    assert result["pass_rate"] == 0.5
    assert result["critical_fails"] == 1
    assert result["errors"] == 1
    assert result["median_tps"] == 40.0
    assert result["median_time_sec"] == 4.0


def test_generation_error_counts_even_without_reference():
    entry = _entry(status=STATUS_GENERATION_ERROR, score=None, no_reference=True)

    result = summarize_model("m", [entry])

    assert result["n"] == 1
    assert result["errors"] == 1
    assert result["n_no_reference"] == 0


def test_judge_error_is_excluded_from_score_but_not_from_speed():
    entries = [
        _entry(score=90, tps=10.0, time_sec=1.0),
        _entry(status=STATUS_JUDGE_ERROR, score=None, tps=30.0, time_sec=3.0),
    ]

    result = summarize_model("m", entries)

    assert result["n"] == 1
    assert result["median"] == 90
    assert result["judge_errors"] == 1
    assert result["median_tps"] == 20.0
    assert result["median_time_sec"] == 2.0


def test_answers_without_reference_are_excluded_from_the_score():
    entries = [_entry(score=90), _entry(score=10, no_reference=True)]

    result = summarize_model("m", entries)

    assert result["n"] == 1
    assert result["median"] == 90
    assert result["n_no_reference"] == 1


def test_truncated_answer_can_never_pass():
    entries = [
        _entry(status=STATUS_TRUNCATED, score=95),
        _entry(status=STATUS_TRUNCATED, score=30),
    ]

    result = summarize_model("m", entries)

    assert result["pass_rate"] == 0.0
    assert result["fails"] == 1
    assert result["critical_fails"] == 1
    assert result["median"] == 49.5


def test_speed_medians_are_rounded():
    entries = [
        _entry(tps=10.0, cps=100.0, time_sec=1.0),
        _entry(tps=30.0, cps=300.0, time_sec=3.0),
        _entry(tps=20.123, cps=200.123, time_sec=2.456),
    ]

    result = summarize_model("m", entries)

    assert result["median_tps"] == 20.12
    assert result["median_cps"] == 200.12
    assert result["median_time_sec"] == 2.46


def test_missing_cps_is_skipped_in_the_median():
    entries = [_entry(cps=None), _entry(cps=100.0)]

    assert summarize_model("m", entries)["median_cps"] == 100.0


def test_summarize_without_entries_has_no_numbers():
    result = summarize_model("m", [])

    assert result["n"] == 0
    assert result["mean"] is None
    assert result["median"] is None
    assert result["pass_rate"] is None
    assert result["median_tps"] is None
    assert result["median_cps"] is None
    assert result["median_time_sec"] is None


def test_summarize_reports_length_and_tokens_per_pass():
    entries = [
        _entry(score=90, tokens=100, chars=200),
        _entry(score=50, tokens=300, chars=400),
    ]

    result = summarize_model("m", entries)

    assert result["avg_chars"] == 300
    assert result["tokens_per_pass"] == 400


def test_tokens_per_pass_is_none_without_a_pass():
    result = summarize_model("m", [_entry(score=10, tokens=100, chars=50)])

    assert result["tokens_per_pass"] is None
    assert result["avg_chars"] == 50


def test_score_per_gb_uses_decimal_gigabytes():
    result = summarize_model("m", _scored(80, 80), {"size_bytes": 2_000_000_000})

    assert result["score_per_gb"] == 40.0
    assert result["size_bytes"] == 2_000_000_000


def test_footprint_is_optional():
    result = summarize_model("m", _scored(80))

    assert result["score_per_gb"] is None
    assert result["avg_chars"] is None
    assert result["tokens_per_pass"] is None
    assert result["size_bytes"] is None
    assert result["memory_bytes"] is None
    assert result["vram_bytes"] is None


def test_footprint_memory_is_passed_through():
    footprint = {"size_bytes": 1, "memory_bytes": 3, "vram_bytes": 2}

    result = summarize_model("m", _scored(80), footprint)

    assert (result["memory_bytes"], result["vram_bytes"]) == (3, 2)


# --- recommend --------------------------------------------------------------


def test_recommend_picks_fastest_model_above_the_pass_rate_threshold():
    models = [
        _stats("slow-best", pass_rate=1.0, time_sec=5.0),
        _stats("fast-good", pass_rate=0.8, time_sec=2.0),
        _stats("fastest-weak", pass_rate=0.5, time_sec=1.0),
    ]

    assert recommend(models) == {
        "model": "fast-good",
        "rule": RULE_FASTEST_ABOVE_THRESHOLD,
        "confidence": CONFIDENCE_HIGH,
    }


def test_recommend_breaks_speed_ties_by_median_then_name():
    models = [
        _stats("b", median=80, time_sec=2.0),
        _stats("a", median=80, time_sec=2.0),
        _stats("c", median=70, time_sec=2.0),
    ]

    assert recommend(models)["model"] == "a"
    assert recommend([_stats("b", median=90), _stats("a", median=80)])["model"] == "b"


def test_recommend_falls_back_to_highest_median_when_nobody_qualifies():
    models = [
        _stats("a", median=60, pass_rate=0.4),
        _stats("b", median=70, pass_rate=0.6),
        _stats("c", median=70, pass_rate=0.65),
    ]

    result = recommend(models)

    assert result["model"] == "c"
    assert result["rule"] == RULE_HIGHEST_MEDIAN


def test_recommend_marks_few_questions_as_low_confidence():
    result = recommend([_stats("a", n=MIN_QUESTIONS - 1)])

    assert result["model"] == "a"
    assert result["confidence"] == CONFIDENCE_LOW


@pytest.mark.parametrize("models", [[], [_stats("a", n=0)]])
def test_recommend_without_graded_models_recommends_nothing(models):
    assert recommend(models) == {
        "model": None,
        "rule": RULE_NONE_GRADED,
        "confidence": CONFIDENCE_LOW,
    }


def test_recommend_copes_with_a_qualified_model_without_timings():
    models = [_stats("a", time_sec=None), _stats("b", time_sec=3.0)]

    assert recommend(models)["model"] == "b"


def test_thresholds_are_the_constants_the_aggregation_uses():
    assert thresholds() == {
        "pass_min_score": PASS_MIN_SCORE,
        "critical_below": CRITICAL_BELOW,
        "pass_rate": PASS_RATE_THRESHOLD,
        "min_questions": MIN_QUESTIONS,
    }


def test_an_answer_that_is_not_graded_yet_counts_for_speed_but_not_for_the_score():
    entries = [
        _entry(score=90, tps=10.0, time_sec=1.0),
        _entry(score=None, tps=30.0, time_sec=3.0),
        _entry(status=STATUS_TRUNCATED, score=None, no_reference=True),
    ]

    result = summarize_model("m", entries)

    assert result["n"] == 1
    assert result["median"] == 90
    assert result["n_no_reference"] == 0
    assert result["median_tps"] == 30.0
    assert result["median_time_sec"] == 2.0


def test_a_run_with_nothing_graded_yet_recommends_nothing():
    stats = [summarize_model("m", [_entry(score=None)])]

    assert stats[0]["n"] == 0
    assert recommend(stats)["rule"] == RULE_NONE_GRADED


# --- limits of a project ----------------------------------------------------


def test_custom_limits_move_the_buckets():
    limits = {**thresholds(), "pass_min_score": 90, "critical_below": 50}

    result = summarize_model("m", _scored(95, 80, 60, 40), limits=limits)

    assert result["pass_rate"] == 0.25
    assert (result["fails"], result["critical_fails"]) == (2, 1)


def test_a_truncated_answer_is_capped_below_a_custom_pass_score():
    limits = {**thresholds(), "pass_min_score": 90}

    result = summarize_model(
        "m", [_entry(status=STATUS_TRUNCATED, score=95)], limits=limits
    )

    assert result["median"] == 89
    assert result["pass_rate"] == 0.0


def test_recommend_uses_the_custom_pass_rate_and_question_count():
    models = [_stats("a", n=3, pass_rate=0.5)]
    limits = {**thresholds(), "pass_rate": 0.4, "min_questions": 3}

    result = recommend(models, limits)

    assert result["rule"] == RULE_FASTEST_ABOVE_THRESHOLD
    assert result["confidence"] == CONFIDENCE_HIGH
    assert recommend(models)["rule"] == RULE_HIGHEST_MEDIAN


def test_summarize_questions_groups_the_entries_of_every_label():
    questions = [
        {
            "no_reference": False,
            "results": [
                {**_entry(score=90), "model_name": "a"},
                {**_entry(score=50), "model_name": "b"},
            ],
        },
        {
            "no_reference": False,
            "results": [{**_entry(score=70), "model_name": "a"}],
        },
    ]
    footprints = {"a": {"size_bytes": 2_000_000_000}, "b": {}, "c": {}}

    result = summarize_questions(questions, ["a", "b", "c"], footprints)

    assert [m["model"] for m in result] == ["a", "b", "c"]
    assert (result[0]["n"], result[0]["mean"]) == (2, 80.0)
    assert result[0]["score_per_gb"] == 40.0
    assert result[1]["n"] == 1
    assert result[2]["n"] == 0


def test_a_missing_tps_is_skipped_in_the_median():
    entries = [_entry(tps=None), _entry(tps=30.0)]

    assert summarize_model("m", entries)["median_tps"] == 30.0
    assert summarize_model("m", [_entry(tps=None)])["median_tps"] is None


def _grade(score, category="x", status="ok"):
    return {"status": status, "score": score, "category": category}


@pytest.mark.parametrize(
    "scores, mean, disagreement",
    [((90, 71), 80.5, False), ((90, 70), 80, True), ((69, 70, 70), 69.7, False)],
)
def test_the_score_is_the_mean_of_the_judges(scores, mean, disagreement):
    verdict = combine_grades([_grade(score) for score in scores])

    assert (verdict.score, verdict.disagreement) == (mean, disagreement)


def test_a_failed_judge_is_left_out_of_the_mean():
    failed = _grade(None, None, "judge_error")

    assert combine_grades([_grade(80, "acceptable"), failed]) == (
        "ok",
        80,
        "acceptable",
        False,
    )
    assert combine_grades([failed]).status == "judge_error"
    assert combine_grades([]).status is None


def test_without_a_judge_a_failed_generation_is_no_zero():
    entry = {
        "status": "generation_error",
        "score": None,
        "no_reference": False,
        "tps": None,
        "cps": None,
        "time_sec": None,
    }

    stats = summarize_model("m", [{**entry, "gradeable": False}])

    assert (stats["n"], stats["errors"]) == (0, 1)
