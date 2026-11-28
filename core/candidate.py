"""The candidate phase: every candidate answers every question.

Uses only the candidate provider of the run. The model is loaded once and
unloaded from that provider when its answers are done.
"""

from collections.abc import Callable

from .prompts import build_answer_prompt, read_reply
from .provider import KEEP_ALIVE, loaded
from .run import PHASE_ANSWER, Run, RunCancelled, TokenBatch
from .scoring import STATUS_GENERATION_ERROR, STATUS_OK, STATUS_TRUNCATED

# Small models can loop forever; the cap keeps one bad answer from stalling a run.
CANDIDATE_OPTIONS = {"num_predict": 1000}

_SUMMED_METRICS = (
    "total_time_sec",
    "load_time_sec",
    "eval_time_sec",
    "tokens_generated",
)


def empty_metrics() -> dict:
    return {
        "total_time_sec": 0,
        "load_time_sec": 0,
        "eval_time_sec": 0,
        "tokens_generated": 0,
        "tokens_per_second": 0,
    }


def add_metrics(total: dict, metrics: dict) -> None:
    for key in _SUMMED_METRICS:
        total[key] = round(total[key] + metrics[key], 2)
    if total["eval_time_sec"] > 0:
        total["tokens_per_second"] = round(
            total["tokens_generated"] / total["eval_time_sec"], 2
        )


def answer_all(
    run: Run,
    model: str,
    questions: list,
    metrics: dict,
    footprint: dict,
    on_answer: Callable | None = None,
) -> None:
    """One candidate answers the questions it has not answered yet.

    The model is loaded once, and only if something is left to answer.
    After the first answer that was generated, the memory the loaded model
    takes is read once (unless a resumed run already has it).

    Args:
        footprint (dict): Updated in place with memory_bytes and vram_bytes.
        on_answer (Callable, optional): Called with the question and the
            saved entry right after each answer.
    """
    pending = [
        question
        for question in questions
        if not run.is_done(PHASE_ANSWER, model, question["id"])
    ]
    if not pending:
        return

    run.emit("candidate_start", PHASE_ANSWER, model)

    provider = run.providers.candidate
    measured = footprint["memory_bytes"] is not None
    with loaded(provider, model):
        for question in pending:
            run.check()
            entry = answer(run, model, question, metrics)
            if not measured and entry["status"] != STATUS_GENERATION_ERROR:
                measured = True
                memory = provider.get_loaded(model)
                if memory:
                    footprint["memory_bytes"] = memory["size"]
                    footprint["vram_bytes"] = memory["size_vram"]
            if on_answer:
                on_answer(question, entry)


def answer(run: Run, model: str, question: dict, metrics: dict) -> dict:
    run.emit("answer_start", PHASE_ANSWER, model, question["id"])

    batch = TokenBatch(
        lambda text: run.emit(
            "answer_token", PHASE_ANSWER, model, question["id"], text=text
        )
    )
    result = run.providers.candidate.generate_stream(
        model,
        build_answer_prompt(question["question"]),
        think=False,
        options=CANDIDATE_OPTIONS,
        keep_alive=KEEP_ALIVE,
        on_token=batch.push,
        cancel=run.cancel,
    )
    if result.get("cancelled"):
        # Nothing is saved for a cut-off answer: a resumed run redoes it.
        raise RunCancelled()
    batch.flush()
    entry = answer_entry(model, result)
    question["results"].append(entry)
    if result["success"]:
        add_metrics(metrics, result["metrics"])

    run.complete(
        "answer_done",
        PHASE_ANSWER,
        model,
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
