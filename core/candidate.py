"""The candidate phase: every candidate answers every question.

Uses only the candidate provider of the run. The model is loaded once and
unloaded from that provider when its answers are done. Every answer is saved in
the store of the run before its step is reported as finished.
"""

from collections.abc import Callable

from .project import Candidate, Question, answer_input_sha256, resolved_params
from .prompts import build_answer_prompt, read_reply
from .provider import KEEP_ALIVE, loaded, split_params
from .run import PHASE_ANSWER, Run, RunCancelled, TokenBatch
from .scoring import STATUS_GENERATION_ERROR, STATUS_OK, STATUS_TRUNCATED
from .store import KIND_ANSWER, CallRecord


def answer_candidates(
    run: Run,
    on_answer: Callable[[str, str, str], None] | None = None,
) -> None:
    """Runs every candidate sequentially over its pending questions."""
    for candidate in run.project.candidates:
        answer_candidate(run, candidate, on_answer)


def answer_candidate(
    run: Run,
    candidate: Candidate,
    on_answer: Callable[[str, str, str], None] | None = None,
) -> None:
    """One candidate answers the questions it has not answered yet.

    The model is loaded once, and only if something is left to answer.
    After the first answer that was generated, the memory the loaded model
    takes and what the server tells about it (quantization, size, context
    window) are read once and saved with the model.

    Args:
        on_answer (Callable, optional): Called with `(question_id, answer_id,
            status)` right after each answer is saved.
    """
    label = candidate.label
    pending = list(run.store.pending_answers(candidate.id))
    if not pending:
        return

    run.emit("candidate_start", PHASE_ANSWER, label)

    provider = run.client(candidate.provider)
    measured = False
    with loaded(provider, candidate.model):
        for question in pending:
            run.check()
            answer_id, status = answer(run, candidate, question)
            if not measured and status != STATUS_GENERATION_ERROR:
                measured = True
                memory = provider.get_loaded(candidate.model)
                if memory:
                    run.store.upsert_model(
                        candidate.provider,
                        candidate.model,
                        memory_bytes=memory["size"],
                        vram_bytes=memory["size_vram"],
                    )
                run.store.upsert_model(
                    candidate.provider,
                    candidate.model,
                    **provider.get_model_info(candidate.model),
                )
            if on_answer:
                on_answer(question.id, answer_id, status)


def answer(run: Run, candidate: Candidate, question: Question) -> tuple[str, str]:
    label = candidate.label
    run.emit("answer_start", PHASE_ANSWER, label, question.id)

    batch = TokenBatch(
        lambda text: run.emit(
            "answer_token", PHASE_ANSWER, label, question.id, text=text
        )
    )
    think, options = split_params(resolved_params(run.project, candidate))
    with run.track_call("candidate") as concurrency:
        result = run.client(candidate.provider).generate_stream(
            candidate.model,
            build_answer_prompt(question.question),
            think=think,
            options=options,
            keep_alive=KEEP_ALIVE,
            timeout=run.execution.timeout_s,
            on_token=batch.push,
            cancel=run.cancel,
        )
    if result.get("cancelled"):
        # Nothing is saved for a cut-off answer: a resumed run redoes it.
        raise RunCancelled()
    batch.flush()

    entry = answer_entry(result)
    call_id = run.store.add_call(
        KIND_ANSWER,
        CallRecord.from_result(
            candidate.provider,
            candidate.model,
            result,
            concurrency=concurrency,
            params=options,
            runtime_version=run.versions.get(candidate.provider),
        ),
    )
    answer_id = run.store.add_answer(
        question.id,
        candidate.id,
        status=entry["status"],
        text=entry["answer"],
        done_reason=entry["done_reason"],
        error=entry["error"],
        truncated=entry["truncated"],
        call_id=call_id,
        input_sha256=answer_input_sha256(run.project, candidate, question),
    )

    run.complete(
        "answer_done",
        PHASE_ANSWER,
        label,
        question.id,
        success=result["success"],
        error=entry["error"],
    )
    return answer_id, entry["status"]


def answer_entry(result: dict) -> dict:
    entry = {
        "answer": "",
        "status": STATUS_GENERATION_ERROR,
        "truncated": False,
        "done_reason": "",
        "error": result.get("error"),
    }
    if result["success"]:
        text, truncated = read_reply(result)
        entry.update(
            answer=text,
            status=STATUS_TRUNCATED if truncated else STATUS_OK,
            truncated=truncated,
            done_reason=result.get("done_reason") or "",
        )
    return entry
