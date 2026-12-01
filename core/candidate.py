"""The candidate phase: every candidate answers every question.

Uses only the candidate provider of the run. The model is loaded once and
unloaded from that provider when its answers are done. Every answer is saved in
the store of the run before its step is reported as finished.
"""

from collections.abc import Callable

from .project import Candidate, answer_input_sha256, resolved_params
from .prompts import build_answer_prompt, read_reply
from .provider import KEEP_ALIVE, generate_options, loaded
from .run import PHASE_ANSWER, Run, RunCancelled, TokenBatch
from .scoring import STATUS_GENERATION_ERROR, STATUS_OK, STATUS_TRUNCATED
from .store import KIND_ANSWER, CallRecord


def answer_all(
    run: Run,
    candidate: Candidate,
    questions: list,
    on_answer: Callable | None = None,
) -> None:
    """One candidate answers the questions it has not answered yet.

    The model is loaded once, and only if something is left to answer.
    After the first answer that was generated, the memory the loaded model
    takes is read once and saved with the model.

    Args:
        on_answer (Callable, optional): Called with the question and the
            saved entry right after each answer.
    """
    label = candidate.label
    pending = [
        question
        for question in questions
        if not run.is_done(PHASE_ANSWER, label, question["id"])
    ]
    if not pending:
        return

    run.emit("candidate_start", PHASE_ANSWER, label)

    provider = run.providers.candidate
    measured = False
    with loaded(provider, candidate.model):
        for question in pending:
            run.check()
            entry = answer(run, candidate, question)
            if not measured and entry["status"] != STATUS_GENERATION_ERROR:
                measured = True
                memory = provider.get_loaded(candidate.model)
                if memory:
                    run.store.upsert_model(
                        candidate.provider,
                        candidate.model,
                        memory_bytes=memory["size"],
                        vram_bytes=memory["size_vram"],
                    )
            if on_answer:
                on_answer(question, entry)


def answer(run: Run, candidate: Candidate, question: dict) -> dict:
    label = candidate.label
    run.emit("answer_start", PHASE_ANSWER, label, question["id"])

    batch = TokenBatch(
        lambda text: run.emit(
            "answer_token", PHASE_ANSWER, label, question["id"], text=text
        )
    )
    options = generate_options(resolved_params(run.project, candidate))
    result = run.providers.candidate.generate_stream(
        candidate.model,
        build_answer_prompt(question["question"]),
        think=False,
        options=options,
        keep_alive=KEEP_ALIVE,
        on_token=batch.push,
        cancel=run.cancel,
    )
    if result.get("cancelled"):
        # Nothing is saved for a cut-off answer: a resumed run redoes it.
        raise RunCancelled()
    batch.flush()

    entry = answer_entry(label, result)
    call_id = run.store.add_call(
        KIND_ANSWER,
        CallRecord.from_result(
            candidate.provider,
            candidate.model,
            result,
            params=options,
            runtime_version=run.versions.get(candidate.provider),
        ),
    )
    entry["answer_id"] = run.store.add_answer(
        question["id"],
        candidate.id,
        status=entry["status"],
        text=entry["answer"],
        done_reason=entry["done_reason"],
        error=entry["error"],
        truncated=entry["truncated"],
        call_id=call_id,
        input_sha256=answer_input_sha256(
            run.project, candidate, run.project_questions[question["id"]]
        ),
    )
    question["results"].append(entry)

    run.complete(
        "answer_done",
        PHASE_ANSWER,
        label,
        question["id"],
        success=result["success"],
        error=entry["error"],
    )
    return entry


def answer_entry(model: str, result: dict) -> dict:
    entry = {
        "model_name": model,
        "answer": "",
        "status": STATUS_GENERATION_ERROR,
        "category": None,
        "score": None,
        "comment": "",
        "truncated": False,
        "done_reason": "",
        "error": result.get("error"),
        "tps": None,
        "cps": None,
        "time_sec": None,
        "tokens": None,
        "chars": None,
    }
    if result["success"]:
        text, truncated = read_reply(result)
        metrics = result["metrics"]
        eval_time = metrics["eval_time_sec"]
        entry.update(
            answer=text,
            status=STATUS_TRUNCATED if truncated else STATUS_OK,
            truncated=truncated,
            done_reason=result["done_reason"],
            tps=metrics["tokens_per_second"],
            tokens=metrics["tokens_generated"],
            chars=len(text),
            # Characters of the cleaned answer, not tokens: tokenizers differ
            # between models, so t/s does not compare across them.
            cps=round(len(text) / eval_time, 2) if eval_time > 0 else None,
            # Answer time without the model load.
            time_sec=round(
                max(metrics["total_time_sec"] - metrics["load_time_sec"], 0), 2
            ),
        )
    return entry
