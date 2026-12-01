"""The judge phases: references, grades and the summary.

Uses only the judge provider of the run. Loading the judge into memory is the
job of the caller (the orchestration decides when it stays loaded). Every call
and every result is saved in the store of the run before its step is reported
as finished.
"""

from .checkpoint import SOURCE_GENERATED, SOURCE_PROVIDED
from .judge import judge_kwargs
from .project import resolved_params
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
from .scoring import (
    STATUS_GENERATION_ERROR,
    STATUS_JUDGE_ERROR,
    recommend,
    summarize_questions,
)
from .store import KIND_GRADE, KIND_REFERENCE, KIND_SUMMARY, CallRecord

MAX_REFERENCE_ATTEMPTS = 2
MAX_GRADE_ATTEMPTS = 3


def judge_generate(
    run: Run,
    kind: str,
    prompt: str,
    system_prompt: str,
    attempt: int = 0,
    format=None,
) -> tuple[dict, str]:
    """One attempt of a judge call. The attempt is saved whatever came of it.

    Returns:
        tuple[dict, str]: The result of `Provider.generate` and the id of the
            saved call.
    """
    judge = run.project.judge
    kwargs = judge_kwargs(
        system_prompt, attempt, format, resolved_params(run.project, judge)
    )
    result = run.providers.judge.generate(judge.model, prompt, **kwargs)
    call_id = run.store.add_call(
        kind,
        CallRecord.from_result(
            judge.provider,
            judge.model,
            result,
            attempt=attempt + 1,
            params=kwargs["options"],
            runtime_version=run.versions.get(judge.provider),
        ),
    )
    return result, call_id


# --- A: references ----------------------------------------------------------


def make_reference(run: Run, question: dict) -> None:
    judge = run.project.judge.model
    if run.is_done(PHASE_REFERENCE, judge, question["id"]):
        return
    run.check()
    run.emit("reference_start", PHASE_REFERENCE, judge, question["id"])

    call_id = None
    if question["reference"]["source"] != SOURCE_PROVIDED:
        text, call_id = generate_reference(run, question["question"])
        if text:
            question["reference"] = {"text": text, "source": SOURCE_GENERATED}
            question["no_reference"] = False

    reference = question["reference"]
    run.store.add_reference(
        question["id"], reference["text"], reference["source"], call_id
    )
    run.complete(
        "reference_done",
        PHASE_REFERENCE,
        judge,
        question["id"],
        success=not question["no_reference"],
        source=reference["source"],
    )


def generate_reference(run: Run, question: str) -> tuple[str | None, str | None]:
    """Returns a complete reference answer and the id of the call that made it,
    or (None, the id of the last call) after the last attempt."""
    call_id = None
    for attempt in range(MAX_REFERENCE_ATTEMPTS):
        result, call_id = judge_generate(
            run,
            KIND_REFERENCE,
            build_answer_prompt(question),
            REFERENCE_SYSTEM,
            attempt,
        )
        if result["success"]:
            text, truncated = read_reply(result)
            if text and not truncated:
                return text, call_id
    return None, call_id


# --- C: grading -------------------------------------------------------------


def grade_entry(run: Run, question: dict, entry: dict) -> None:
    model = entry["model_name"]
    if run.is_done(PHASE_GRADING, model, question["id"]):
        return
    run.check()

    if entry["status"] == STATUS_GENERATION_ERROR:
        # Nothing to grade: the store counts the step as finished.
        run.advance(PHASE_GRADING, model, question["id"])
        return

    run.emit("grading_start", PHASE_GRADING, model, question["id"])
    grade_result, error, call_id = grade(run, question, entry)
    if grade_result:
        entry.update(grade_result)
        run.store.add_grade(
            entry["answer_id"],
            status="ok",
            category=grade_result["category"],
            score=grade_result["score"],
            comment=grade_result["comment"],
            error=None,
            call_id=call_id,
        )
    else:
        entry.update(status=STATUS_JUDGE_ERROR, error=error)
        run.store.add_grade(
            entry["answer_id"],
            status=STATUS_JUDGE_ERROR,
            category=None,
            score=None,
            comment="",
            error=error,
            call_id=call_id,
        )

    run.complete(
        "grading_done",
        PHASE_GRADING,
        model,
        question["id"],
        success=grade_result is not None,
        error=error,
    )


def grade(
    run: Run, question: dict, entry: dict
) -> tuple[dict | None, str | None, str | None]:
    """Grades one answer. Returns (grade, None, call id) or (None, error, call id)."""
    prompt = build_grading_prompt(
        question["question"],
        question["reference"]["text"],
        run.project.criteria,
        question["specific_rationale"],
        entry["answer"],
        entry["truncated"],
    )
    context = resolved_params(run.project, run.project.judge).get("context_length")

    error = "Unknown error."
    call_id = None
    for attempt in range(MAX_GRADE_ATTEMPTS):
        system_prompt = GRADER_SYSTEM
        if attempt > 0:
            system_prompt += f" Your previous reply was rejected: {error}"

        result, call_id = judge_generate(
            run, KIND_GRADE, prompt, system_prompt, attempt, format=GRADE_SCHEMA
        )
        if not result["success"]:
            error = result["error"]
            continue

        # Ollama silently cuts a prompt that does not fit the context window.
        if (
            run.providers.judge.truncates_prompts
            and context is not None
            and result["prompt_eval_count"] >= context
        ):
            return None, "Judge prompt does not fit the context window.", call_id

        try:
            return parse_grade(result["response_text"]), None, call_id
        except GradeError as e:
            error = str(e)

    return None, error, call_id


# --- D: summary -------------------------------------------------------------


def summarize(run: Run, questions: list) -> dict:
    judge = run.project.judge.model
    run.check()
    run.emit("summary_start", PHASE_SUMMARY, judge)

    labels = [candidate.label for candidate in run.project.candidates]
    limits = run.project.scoring.as_dict()
    models = summarize_questions(questions, labels, run.store.footprints(), limits)
    recommendation = recommend(models, limits)

    result, call_id = judge_generate(
        run,
        KIND_SUMMARY,
        build_summary_prompt(models, recommendation),
        SUMMARY_SYSTEM,
    )
    if result["success"]:
        text = remove_think_tags(result["response_text"])
    else:
        text = f"Failed to generate summary: {result['error']}"

    summary = {"models": models, "recommendation": recommendation, "text": text}
    run.store.add_analysis(summary, call_id)
    run.complete("summary_done", PHASE_SUMMARY, judge, success=result["success"])
    return summary
