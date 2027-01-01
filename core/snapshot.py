"""The snapshot of a run: everything the UI and the exports show, in one dict.

The store gives the current rows; this module shapes them. Run state (the list of
finished steps) is deliberately not in the result.
"""

import json

from .project import resolved_params
from .scoring import (
    HUMAN_OVERRIDE,
    STATUS_GENERATION_ERROR,
    STATUS_JUDGE_ERROR,
    combine_grades,
    recommend,
    summarize_questions,
)
from .store import FORMAT_VERSION, Store

_SUMMED_METRICS = (
    "total_time_sec",
    "load_time_sec",
    "eval_time_sec",
    "tokens_generated",
)


def _empty_metrics() -> dict:
    return {
        "total_time_sec": 0,
        "load_time_sec": 0,
        "eval_time_sec": 0,
        "tokens_generated": 0,
        "tokens_per_second": 0,
    }


def _add_metrics(total: dict, metrics: dict) -> None:
    for key in _SUMMED_METRICS:
        total[key] = round(total[key] + metrics[key], 2)
    if total["eval_time_sec"] > 0:
        total["tokens_per_second"] = round(
            total["tokens_generated"] / total["eval_time_sec"], 2
        )


def build_snapshot(store: Store) -> dict:
    """The run as one dict: the shape of the results API.

    Entries are flat: the answer, its grade and its timings together, named by
    the label of the candidate. Without a stored analysis (a stopped or failed
    run) the summary is computed from what is graded so far.
    """
    project = store.project
    rows = store.read_results()

    labels = [c.label for c in project.candidates]
    slots = {(a["question_id"], a["candidate_id"]): a for a in rows.answers}

    questions = []
    for question in project.questions:
        provided = (
            question.reference,
            "provided"
            if question.reference
            else ("none" if project.reference_judge else "off"),
        )
        text, source = rows.references.get(question.id, provided)
        results = []
        for candidate in project.candidates:
            answer = slots.get((question.id, candidate.id))
            if answer is not None:
                grades = rows.grades.get(answer["id"], ())
                results.append(
                    _entry(
                        candidate,
                        answer,
                        grades,
                        rows.human_scores.get(answer["id"]),
                        project.human.mode if project.human else HUMAN_OVERRIDE,
                    )
                )
        questions.append(
            {
                "id": question.id,
                "tag": question.tag,
                "question": question.question,
                "specific_rationale": question.specific_rationale,
                "reference": {"text": text, "source": source},
                "no_reference": source == "none",
                "results": results,
            }
        )

    metrics = {label: _empty_metrics() for label in labels}
    by_id = {c.id: c.label for c in project.candidates}
    for answer in rows.answers:
        if (
            answer["candidate_id"] in by_id
            and answer["status"] != STATUS_GENERATION_ERROR
            and answer["total_sec"] is not None
        ):
            _add_metrics(
                metrics[by_id[answer["candidate_id"]]],
                {
                    "total_time_sec": answer["total_sec"],
                    "load_time_sec": answer["load_sec"] or 0,
                    "eval_time_sec": answer["eval_sec"] or 0,
                    "tokens_generated": answer["output_tokens"] or 0,
                },
            )

    limits = project.scoring.as_dict()
    summary = rows.summary
    if summary is None:
        stats = summarize_questions(
            questions,
            labels,
            rows.footprints,
            limits,
            human_mode=project.human.mode if project.human else HUMAN_OVERRIDE,
            gradeable=None if project.judges else set(rows.sampled_questions),
        )
        summary = {
            "models": stats,
            "recommendation": recommend(stats, limits),
            "text": "",
        }

    # The first judge stands for the run where the UI shows one judge.
    first = project.judges[0] if project.judges else None
    return {
        "schema_version": FORMAT_VERSION,
        "task_id": rows.run["run_id"],
        "judges": [
            {"id": j.id, "provider": j.provider, "model": j.model}
            for j in project.judges
        ],
        "judge_model": first.model if first else "",
        "judge_provider": first.provider if first else "",
        "mode": rows.run["mode"],
        "judge_is_candidate": any(
            c.provider == j.provider and c.model == j.model
            for c in project.candidates
            for j in project.judges
        ),
        "reference_judge": project.reference_judge,
        "summary_judge": project.summary_judge,
        "human": {
            "percent": project.human.percent,
            "mode": project.human.mode,
            "question_ids": rows.sampled_questions,
            **rows.review,
        }
        if project.human
        else None,
        "status": rows.run["status"],
        "error": rows.run["error"],
        "error_kind": rows.run["error_kind"],
        "progress": {"done": rows.done, "total": rows.run["total_steps"]},
        "candidates": labels,
        "candidate_ids": [c.id for c in project.candidates],
        "base_rationale": project.criteria,
        "thresholds": limits,
        "finished_at": rows.run["finished_at"],
        "run": {
            "started_at": rows.run["created_at"],
            "lmao_version": rows.run["lmao_version"],
            "warnings": json.loads(rows.run["warnings"]),
            "hosts": rows.hosts,
            "providers": [
                {
                    "id": row["id"],
                    "kind": row["kind"],
                    "exposure": row["exposure"],
                    "can_unload": bool(row["can_unload"]),
                    "runtime": {
                        "name": row["runtime_name"],
                        "version": row["runtime_version"],
                    },
                }
                for row in rows.providers
            ],
            "models": [
                {
                    "provider": row["provider_id"],
                    "model": row["model"],
                    "digest": row["digest"],
                    "quantization": row["quantization"],
                    "size_bytes": row["size_bytes"],
                    "memory_bytes": row["memory_bytes"],
                    "vram_bytes": row["vram_bytes"],
                    "n_ctx": row["n_ctx"],
                }
                for row in rows.models
            ],
        },
        "settings": {
            "judge": resolved_params(project, first) if first else {},
            "candidates": {
                c.label: resolved_params(project, c) for c in project.candidates
            },
        },
        "questions_results": questions,
        "summary": summary,
        "metrics": metrics,
    }


def _entry(candidate, answer, grades, human_score, human_mode) -> dict:
    """One answer with its grades and timings, flat."""
    text = answer["text"]
    entry = {
        "model_name": candidate.label,
        "candidate_id": candidate.id,
        "provider": candidate.provider,
        "answer_id": answer["id"],
        "answer": text,
        "status": answer["status"],
        "category": None,
        "score": None,
        "comment": "",
        "truncated": bool(answer["truncated"]),
        "done_reason": answer["done_reason"] or "",
        "error": answer["error"],
        "tps": None,
        "cps": None,
        "time_sec": None,
        "tokens": None,
        "chars": None,
        "load_time_sec": None,
        "eval_time_sec": None,
        "total_time_sec": None,
        "judge_provider": None,
        "judge_model": None,
        "disagreement": False,
        "human_score": human_score,
        "judgments": [],
    }
    if answer["status"] != STATUS_GENERATION_ERROR:
        total, load, evaluation = (
            answer["total_sec"],
            answer["load_sec"],
            answer["eval_sec"],
        )
        entry.update(
            tps=answer["tokens_per_second"],
            tokens=answer["output_tokens"],
            chars=len(text),
            # Characters of the cleaned answer per second, not tokens: tokenizers
            # differ between models.
            cps=round(len(text) / evaluation, 2) if evaluation else None,
            # Answer time without the model load.
            time_sec=(
                round(max(total - load, 0), 2)
                if total is not None and load is not None
                else None
            ),
            load_time_sec=load,
            eval_time_sec=evaluation,
            total_time_sec=total,
        )
    if grades or human_score is not None:
        _add_grades(entry, grades, human_mode)
    return entry


def _add_grades(entry: dict, grades, human_mode: str) -> None:
    judgments = [
        {
            "judge": g["judge_id"],
            "judge_provider": g["judge_provider"],
            "judge_model": g["judge_model"],
            "status": g["status"],
            "category": g["category"],
            "score": g["score"],
            "comment": g["comment"],
            "error": g["error"],
        }
        for g in grades
    ]
    verdict = combine_grades(judgments, entry["human_score"], human_mode)
    graded = [j for j in judgments if j["status"] != STATUS_JUDGE_ERROR]
    entry.update(judgments=judgments, disagreement=verdict.disagreement)
    if judgments:
        entry.update(
            judge_provider=judgments[0]["judge_provider"],
            judge_model=", ".join(j["judge_model"] for j in judgments),
        )
    if verdict.status == STATUS_JUDGE_ERROR:
        entry.update(status=STATUS_JUDGE_ERROR, error=judgments[0]["error"])
        return
    comments = [
        j["comment"] if len(judgments) == 1 else f"{j['judge_model']}: {j['comment']}"
        for j in graded
    ]
    entry.update(
        category=verdict.category,
        score=verdict.score,
        comment="\n\n".join(comments),
    )
