"""The judge phases: references, grades and the summary.

Uses only the judge provider of the run. Loading the judge into memory is the
job of the caller (the orchestration decides when it stays loaded).
"""

from .checkpoint import SOURCE_GENERATED, SOURCE_PROVIDED, aggregate
from .judge import JUDGE_NUM_CTX, judge_kwargs
from .prompts import (
    GRADE_SCHEMA,
    GRADER_SYSTEM,
    REFERENCE_SYSTEM,
    SUMMARY_SYSTEM,
    GradeError,
    build_answer_prompt,
    build_grading_prompt,
    build_summary_prompt,
    parse_grade,
    read_reply,
    remove_think_tags,
)
from .run import PHASE_GRADING, PHASE_REFERENCE, PHASE_SUMMARY, Run
from .scoring import STATUS_GENERATION_ERROR, STATUS_JUDGE_ERROR, recommend

MAX_REFERENCE_ATTEMPTS = 2
MAX_GRADE_ATTEMPTS = 3


def judge_generate(
    run: Run,
    judge: str,
    prompt: str,
    system_prompt: str,
    attempt=0,
    format=None,
) -> dict:
    return run.providers.judge.generate(
        judge, prompt, **judge_kwargs(system_prompt, attempt, format)
    )


# --- A: references ----------------------------------------------------------


def make_reference(run: Run, judge: str, question: dict) -> None:
    if run.is_done(PHASE_REFERENCE, judge, question["id"]):
        return
    run.check()
    run.emit("reference_start", PHASE_REFERENCE, judge, question["id"])

    if question["reference"]["source"] != SOURCE_PROVIDED:
        text = generate_reference(run, judge, question["question"])
        if text:
            question["reference"] = {"text": text, "source": SOURCE_GENERATED}
            question["no_reference"] = False

    run.complete(
        "reference_done",
        PHASE_REFERENCE,
        judge,
        question["id"],
        success=not question["no_reference"],
        source=question["reference"]["source"],
    )


def generate_reference(run: Run, judge: str, question: str) -> str | None:
    """Returns a complete reference answer, or None after the last attempt."""
    for attempt in range(MAX_REFERENCE_ATTEMPTS):
        result = judge_generate(
            run, judge, build_answer_prompt(question), REFERENCE_SYSTEM, attempt
        )
        if result["success"]:
            text, truncated = read_reply(result)
            if text and not truncated:
                return text
    return None


# --- C: grading -------------------------------------------------------------


def grade_entry(
    run: Run, judge: str, question: dict, base_rationale: str, entry: dict
) -> None:
    model = entry["model_name"]
    if run.is_done(PHASE_GRADING, model, question["id"]):
        return
    run.check()

    if entry["status"] == STATUS_GENERATION_ERROR:
        run.advance(PHASE_GRADING, model, question["id"])
        return

    run.emit("grading_start", PHASE_GRADING, model, question["id"])
    grade_result, error = grade(run, judge, question, base_rationale, entry)
    if grade_result:
        entry.update(grade_result)
    else:
        entry.update(status=STATUS_JUDGE_ERROR, error=error)

    run.complete(
        "grading_done",
        PHASE_GRADING,
        model,
        question["id"],
        success=grade_result is not None,
        error=error,
    )


def grade(
    run: Run, judge: str, question: dict, base_rationale: str, entry: dict
) -> tuple[dict | None, str | None]:
    """Grades one answer. Returns (grade, None) or (None, error)."""
    prompt = build_grading_prompt(
        question["question"],
        question["reference"]["text"],
        base_rationale,
        question["specific_rationale"],
        entry["answer"],
        entry["truncated"],
    )

    error = "Unknown error."
    for attempt in range(MAX_GRADE_ATTEMPTS):
        system_prompt = GRADER_SYSTEM
        if attempt > 0:
            system_prompt += f" Your previous reply was rejected: {error}"

        result = judge_generate(
            run, judge, prompt, system_prompt, attempt, format=GRADE_SCHEMA
        )
        if not result["success"]:
            error = result["error"]
            continue

        # Ollama silently cuts a prompt that does not fit the context window.
        if (
            run.providers.judge.truncates_prompts
            and result["prompt_eval_count"] >= JUDGE_NUM_CTX
        ):
            return None, "Judge prompt does not fit the context window."

        try:
            return parse_grade(result["response_text"]), None
        except GradeError as e:
            error = str(e)

    return None, error


# --- D: summary -------------------------------------------------------------


def summarize(
    run: Run,
    judge: str,
    questions: list,
    candidates: list,
    footprints: dict,
) -> dict:
    run.check()
    run.emit("summary_start", PHASE_SUMMARY, judge)

    models = aggregate(questions, candidates, footprints)
    recommendation = recommend(models)

    result = judge_generate(
        run,
        judge,
        build_summary_prompt(models, recommendation),
        SUMMARY_SYSTEM,
    )
    if result["success"]:
        text = remove_think_tags(result["response_text"])
    else:
        text = f"Failed to generate summary: {result['error']}"

    run.complete("summary_done", PHASE_SUMMARY, judge, success=result["success"])

    return {"models": models, "recommendation": recommendation, "text": text}
