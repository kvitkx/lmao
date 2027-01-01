"""The judge phases: references, grades and the summary.

Uses only the judge provider of the run. Loading the judge into memory is the
job of the caller (the orchestration decides when it stays loaded). Every call
and every result is saved in the store of the run before its step is reported
as finished.
"""

from contextlib import nullcontext

from .checkpoint import (
    SOURCE_GENERATED,
    SOURCE_NONE,
    SOURCE_OFF,
    SOURCE_PROVIDED,
)
from .judge import judge_kwargs
from .project import Judge, Question, resolved_params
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
from .provider import loaded
from .run import PHASE_GRADING, PHASE_REFERENCE, PHASE_SUMMARY, Run
from .scoring import (
    STATUS_GENERATION_ERROR,
    STATUS_JUDGE_ERROR,
    recommend,
    summarize_rows,
)
from .store import KIND_GRADE, KIND_REFERENCE, KIND_SUMMARY, CallRecord

CONTEXT_OVERFLOW = "Judge prompt does not fit the context window."


def judge_generate(
    run: Run,
    judge: Judge,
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
    kwargs = judge_kwargs(
        system_prompt, attempt, format, resolved_params(run.project, judge)
    )
    with run.track_call("judge") as concurrency:
        result = run.client(judge.provider).generate(
            judge.model,
            prompt,
            timeout=run.execution.timeout_s,
            **kwargs,
        )
    call_id = run.store.add_call(
        kind,
        CallRecord.from_result(
            judge.provider,
            judge.model,
            result,
            attempt=attempt + 1,
            concurrency=concurrency,
            params=kwargs["options"],
            runtime_version=run.versions.get(judge.provider),
        ),
    )
    return result, call_id


# --- A: references ----------------------------------------------------------


def make_references(run: Run) -> None:
    """Generates or records references for every pending question under one load."""
    pending = list(run.store.pending_references())
    if not pending:
        return
    judge_id = run.project.reference_judge
    model = None
    if judge_id and any(not q.reference for q in pending):
        model = run.project.judge_by_id(judge_id).model
    client = run.client(run.project.judge_by_id(judge_id).provider) if model else None
    with loaded(client, model) if model else nullcontext():
        for question in pending:
            make_reference(run, question)


def make_reference(run: Run, question: Question) -> None:
    judge_id = run.project.reference_judge
    judge = "" if judge_id is None else run.project.judge_by_id(judge_id).model
    run.check()
    run.emit("reference_start", PHASE_REFERENCE, judge, question.id)

    call_id = None
    if question.reference:
        text = question.reference
        source = SOURCE_PROVIDED
    elif judge_id is None:
        text, source = None, SOURCE_OFF
    else:
        text, call_id = generate_reference(run, question.question)
        source = SOURCE_GENERATED if text else SOURCE_NONE

    run.store.add_reference(question.id, text, source, call_id)
    run.complete(
        "reference_done",
        PHASE_REFERENCE,
        judge,
        question.id,
        success=source != SOURCE_NONE,
        source=source,
    )


def generate_reference(run: Run, question: str) -> tuple[str | None, str | None]:
    """Returns a complete reference answer and the id of the call that made it,
    or (None, the id of the last call) after the last attempt."""
    call_id = None
    for attempt in range(run.execution.reference_attempts):
        result, call_id = judge_generate(
            run,
            run.project.judge_by_id(run.project.reference_judge),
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


def grade_answers(run: Run, judge: Judge) -> None:
    """Grades what one judge has not graded yet."""
    for item in run.store.pending_grades(judge.id):
        grade_answer(run, judge, item["answer_id"])


def grade_answer(run: Run, judge: Judge, answer_id: str) -> None:
    run.check()
    inp = run.store.grading_input(answer_id)
    if inp["status"] == STATUS_GENERATION_ERROR:
        return

    model = run.candidate_labels[inp["candidate_id"]]
    question_id = inp["question_id"]
    run.emit("grading_start", PHASE_GRADING, model, question_id, judge=judge.id)
    grade_result, error, call_id = grade(run, judge, inp)
    if grade_result:
        run.store.add_grade(
            answer_id,
            judge.id,
            status="ok",
            category=grade_result["category"],
            score=grade_result["score"],
            comment=grade_result["comment"],
            error=None,
            call_id=call_id,
        )
    else:
        run.store.add_grade(
            answer_id,
            judge.id,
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
        question_id,
        judge=judge.id,
        success=grade_result is not None,
        error=error,
    )


def grade(
    run: Run, judge: Judge, inp: dict
) -> tuple[dict | None, str | None, str | None]:
    """Grades one answer. Returns (grade, None, call id) or (None, error, call id)."""
    prompt = build_grading_prompt(
        inp["question"],
        inp["reference"],
        run.project.criteria,
        inp["specific_rationale"],
        inp["answer"],
        inp["truncated"],
    )
    context = resolved_params(run.project, judge).get("context_length")

    error = "Unknown error."
    call_id = None
    for attempt in range(run.execution.grade_attempts):
        system_prompt = GRADER_SYSTEM
        if attempt > 0:
            system_prompt += f" Your previous reply was rejected: {error}"

        result, call_id = judge_generate(
            run, judge, KIND_GRADE, prompt, system_prompt, attempt, format=GRADE_SCHEMA
        )
        if not result["success"]:
            error = result["error"]
            # The provider knows the prompt does not fit: another try fails alike.
            if "overflow" in result:
                return None, CONTEXT_OVERFLOW, call_id
            continue

        # Ollama silently cuts a prompt that does not fit the context window.
        if (
            run.client(judge.provider).truncates_prompts
            and context is not None
            and result["prompt_eval_count"] >= context
        ):
            return None, CONTEXT_OVERFLOW, call_id

        try:
            return parse_grade(result["response_text"]), None, call_id
        except GradeError as e:
            error = str(e)

    return None, error, call_id


# --- D: summary -------------------------------------------------------------


def summarize(run: Run) -> None:
    """Writes the summary, unless the project turns it off or a human still has
    answers to grade."""
    if run.skip_review:
        run.store.skip_reviews()
    if run.project.summary_judge is None or run.store.awaits_review():
        return
    writer = run.project.judge_by_id(run.project.summary_judge)
    judge = writer.model
    run.check()
    run.emit("summary_start", PHASE_SUMMARY, judge)

    labels = [candidate.label for candidate in run.project.candidates]
    limits = run.project.scoring.as_dict()
    models = summarize_rows(
        run.store.scoring_rows(), labels, run.store.footprints(), limits
    )
    recommendation = recommend(models, limits)

    result, call_id = judge_generate(
        run,
        writer,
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
