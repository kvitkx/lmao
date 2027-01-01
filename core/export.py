"""Export of a saved run: a selection of its data as JSONL, CSV, Markdown, SQLite or PDF.

No HTTP and no network: a caller gives a `Store` and a `Selection`. The formats
render one list of records (`core.records`).

SQLite is always the whole run file: the selection does not apply to it.

Nothing here reads a key: a run holds none. Everything that comes from a model or
a user is untrusted: CSV cells are defused against spreadsheet formulas, and
Markdown blocks are fenced or quoted.
"""

import csv
import io
import json
import os
import re
import tempfile
from collections import defaultdict
from dataclasses import dataclass

from .checkpoint import RUN_COMPLETED, RUN_RUNNING, RUN_STOPPED
from .form import form_of, partial_form_of
from .project import (
    MAX_PROJECT_BYTES,
    MAX_PROJECT_CHARS,
    Execution,
    Project,
    ProjectError,
    Scoring,
    parse_project,
    parse_project_partial,
)
from .records import (
    TIMINGS,
    ExportError,
    Selection,
    build_records,
    check_selection,
    grade_notes,
    group_records,
    judge_selected,
    merge_slots,
    run_parameters,
    select_results,
    summary_record,
)
from .scoring import memory_parts
from .snapshot import build_snapshot
from .store import Store

# format -> MIME type
FORMATS = {
    "json": "application/json",
    "jsonl": "application/x-ndjson",
    "csv": "text/csv",
    "markdown": "text/markdown",
    "sqlite": "application/vnd.sqlite3",
    "pdf": "application/pdf",
}
EXTENSIONS = {
    "json": "json",
    "jsonl": "jsonl",
    "csv": "csv",
    "markdown": "md",
    "sqlite": "sqlite",
    "pdf": "pdf",
}
REPORT_SCHEMA = "lmao.report/1"

# What a preset changes in the selection of everything, and its default format.
PRESETS = {
    "run_file": {
        "format": "jsonl",
        "include": {
            "run_meta": False,
            "timings": False,
            "answers": False,
            "grades": False,
            "summary": False,
            "judge_summary": False,
        },
    },
    "full": {"format": "sqlite", "include": {}},
    "results": {
        "format": "csv",
        "include": {
            "judge": False,
            "criteria": False,
            "references": False,
            "scoring": False,
            "execution": False,
            "parameters": [],
        },
    },
    "report": {
        "format": "pdf",
        "include": {
            "criteria": False,
            "references": False,
            "execution": False,
            "answers": False,
            "parameters": [],
        },
    },
}

PREVIEW_LINES = 40
PREVIEW_CHARS = 20_000

# A cell that starts with one of these is run as a formula by spreadsheets.
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_BACKTICK_RUN_RE = re.compile(r"`+")
_MISSING = "–"

_TABLE_HEAD = (
    "model",
    "graded",
    "mean",
    "median",
    "pass",
    "fails",
    "critical",
    "errors",
    "judge errors",
    "c/s",
    "t/s",
    "time, s",
    "length",
    "score/GB",
    "tok/pass",
    "memory GB",
)


@dataclass(frozen=True)
class Export:
    """A finished export. `records` is empty for SQLite."""

    content: bytes
    records: list[dict]


# --- JSONL and CSV ----------------------------------------------------------


def _to_jsonl(records: list[dict]) -> str:
    return "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)


def _csv_cell(value):
    """Defuses a text cell that a spreadsheet would read as a formula.

    Numbers are returned as they are; None becomes an empty cell.
    """
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False)
    if isinstance(value, str) and value.startswith(_FORMULA_PREFIXES):
        return "'" + value
    return value


def _result_table(groups: dict, selection: Selection) -> tuple[list, list]:
    questions = {q["id"]: q for q in groups["question"]}
    # A column group per judge, in the order the judges first appear.
    judges = dict.fromkeys(g["judge"] for g in groups["grade"] if g["kind"] == "llm")
    grade_columns = [
        f"{judge}_{name}" for judge in judges for name in ("model", "score", "comment")
    ]
    if any(g["kind"] == "human" for g in groups["grade"]):
        grade_columns.append("human_score")
    columns = [
        "question",
        "tag",
        "model",
        *(("score", "category", "disagreement") if selection.grades else ()),
        "status",
        *(TIMINGS if selection.timings else ()),
        *grade_columns,
        *(("error",) if (selection.answers or selection.grades) else ()),
        *(("answer",) if selection.answers else ()),
        *(("reference",) if selection.references else ()),
    ]
    rows = []
    for (question_id, _), slot in merge_slots(groups).items():
        question = questions[question_id]
        row = {
            **slot,
            "question": question_id,
            "tag": question.get("tag"),
            "reference": question.get("reference"),
        }
        for grade in slot.get("judgments", ()):
            if grade["kind"] == "human":
                row["human_score"] = grade["score"]
            else:
                row[f"{grade['judge']}_model"] = grade["judge_model"]
                row[f"{grade['judge']}_score"] = grade["score"]
                row[f"{grade['judge']}_comment"] = grade["comment"]
        rows.append([row.get(column) for column in columns])
    return columns, rows


def _to_csv(records: list[dict], selection: Selection) -> str:
    """Result rows; without them the summary rows; without them the recipe."""
    groups = group_records(records)
    if selection.answers or selection.grades or selection.timings:
        columns, rows = _result_table(groups, selection)
    elif selection.summary and groups["summary"]:
        models = groups["summary"][0].get("models", [])
        columns = list(models[0]) if models else ["model"]
        rows = [[m.get(column) for column in columns] for m in models]
    else:
        columns = ["section", "id", "key", "value"]
        rows = [
            [record["type"], record.get("id"), key, value]
            for record in records[1:]
            for key, value in record.items()
            if key not in ("type", "id")
        ]
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(columns)
    writer.writerows([_csv_cell(value) for value in row] for row in rows)
    return buffer.getvalue()


# --- Markdown ---------------------------------------------------------------


def _fence(text: str) -> str:
    """Wraps text in a code fence longer than any backtick run inside it."""
    longest = max((len(run) for run in _BACKTICK_RUN_RE.findall(text)), default=0)
    ticks = "`" * max(3, longest + 1)
    return f"{ticks}\n{text}\n{ticks}"


def _quote(text: str) -> str:
    """Turns text into a block quote. A fence left open by a model ends with it."""
    return "\n".join(f"> {line}" if line else ">" for line in text.splitlines())


def _line(value) -> str:
    """One line of text: line breaks cannot start a new heading."""
    return " ".join(str(value if value is not None else "").split())


def _cell(value) -> str:
    """A table cell: one line, pipes escaped, missing values as a dash."""
    if value is None:
        return _MISSING
    return _line(value).replace("|", "\\|")


def _row(cells) -> str:
    return "| " + " | ".join(_cell(cell) for cell in cells) + " |"


def _pairs(values: dict) -> str:
    return " · ".join(f"{_line(k)} {_line(v)}" for k, v in values.items())


def _meta(groups: dict) -> str:
    parts = [f"judge: {_line(j['model'])}" for j in groups["judge"]]
    for run in groups["run"]:
        parts.append(f"mode: {_line(run['mode'])}")
        if run["status"] != RUN_COMPLETED:
            parts.append(f"status: {_line(run['status'])}")
        if run["finished_at"]:
            parts.append(f"finished: {_line(run['finished_at'])}")
    return " · ".join(parts)


def _setup(groups: dict) -> list[str]:
    kinds = {p["id"]: p["kind"] for p in groups["provider"]}
    lines = []
    for kind in ("judge", "candidate"):
        for record in groups[kind]:
            provider = record["provider"]
            line = (
                f"- {kind}: {_line(record.get('label') or record['model'])} "
                f"({_line(provider)}, {_line(kinds[provider])})"
            )
            if record.get("params"):
                line += f": {_pairs(record['params'])}"
            lines.append(line)
    for kind in ("params", "scoring", "execution"):
        for record in groups[kind]:
            values = {k: v for k, v in record.items() if k != "type"}
            lines.append(f"- {kind}: {_pairs(values)}")

    blocks = ["\n".join(lines)] if lines else []
    blocks += [f"Criteria:\n\n{_quote(c['text'])}" for c in groups["criteria"]]
    return ["## Setup", *blocks] if blocks else []


def _recommendation(recommendation: dict) -> str:
    rule = _line(recommendation.get("rule"))
    confidence = _line(recommendation.get("confidence"))
    details = f"rule: {rule}, confidence: {confidence}"
    if recommendation.get("model"):
        return f"Recommended model: {_line(recommendation['model'])} ({details})."
    return f"No model was recommended ({details})."


def _memory(stats: dict) -> str | None:
    """GB in VRAM plus GB in RAM (offload), or all GB when it fits in VRAM."""
    gpu, cpu = memory_parts(stats)
    if gpu is None:
        return None
    if cpu and cpu > 0:
        return f"{gpu:.1f}+{cpu:.1f}"
    return f"{gpu:.1f}"


def _models_table(models: list) -> str:
    rows = [_row(_TABLE_HEAD), _row(["---"] * len(_TABLE_HEAD))]
    for stats in models:
        pass_rate = stats.get("pass_rate")
        rows.append(
            _row(
                [
                    stats.get("model"),
                    stats.get("n"),
                    stats.get("mean"),
                    stats.get("median"),
                    None if pass_rate is None else f"{pass_rate:.0%}",
                    stats.get("fails"),
                    stats.get("critical_fails"),
                    stats.get("errors"),
                    stats.get("judge_errors"),
                    stats.get("median_cps"),
                    stats.get("median_tps"),
                    stats.get("median_time_sec"),
                    stats.get("avg_chars"),
                    stats.get("score_per_gb"),
                    stats.get("tokens_per_pass"),
                    _memory(stats),
                ]
            )
        )
    return "\n".join(rows)


def _summary_blocks(record: dict) -> list[str]:
    blocks = ["## Summary"]
    if record["partial"]:
        blocks.append("Counted over the exported part of the run only.")
    if "recommendation" in record:
        blocks.append(_recommendation(record["recommendation"]))
    if record.get("text"):
        blocks.append(_quote(record["text"]))
    if "models" in record:
        blocks += ["## Models", _models_table(record["models"])]
    return blocks


def _answer_block(slot: dict) -> str:
    keys = [k for k in ("score", "category", "status") if k in slot]
    status = " · ".join(f"{key}: {_cell(slot[key])}" for key in keys)
    if slot.get("disagreement"):
        status += " · disagreement"
    if slot.get("truncated"):
        status += " · truncated"

    blocks = [f"#### {_line(slot['model'])}", status]
    if slot.get("error"):
        blocks.append(_quote(f"Error: {slot['error']}"))
    blocks += [_quote(text) for text in grade_notes(slot)]
    if slot.get("answer"):
        blocks.append(_fence(slot["answer"]))
    return "\n\n".join(blocks)


def _question_blocks(groups: dict, selection: Selection) -> list[str]:
    answers = defaultdict(list)
    for (question_id, _), slot in merge_slots(groups).items():
        answers[question_id].append(slot)

    blocks = []
    for question in groups["question"]:
        tag = _line(question.get("tag"))
        heading = f"### {_line(question['id'])}" + (f" · {tag}" if tag else "")
        blocks += [heading, _quote(question["question"])]
        if question.get("specific_rationale"):
            criteria = question["specific_rationale"]
            blocks.append(f"Criteria:\n\n{_quote(criteria)}")
        if selection.references:
            reference = question.get("reference")
            blocks.append(
                f"Reference answer:\n\n{_fence(reference)}"
                if reference
                else "No reference answer."
            )
        blocks += [_answer_block(slot) for slot in answers[question["id"]]]
    return ["## Questions", *blocks] if blocks else []


def _to_markdown(records: list[dict], selection: Selection, title: str) -> str:
    groups = group_records(records)
    blocks = [f"# {_line(title)}", _meta(groups), *_setup(groups)]
    for record in groups["summary"]:
        blocks += _summary_blocks(record)
    blocks += _question_blocks(groups, selection)
    return "\n\n".join(block for block in blocks if block) + "\n"


# --- the export -------------------------------------------------------------


def atomic_write_bytes(path: str, content: bytes) -> None:
    """Writes `content` to `path` atomically via a temp file in the same dir."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp-", dir=directory)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def build_report(
    store: Store, selection: Selection = Selection(), *, snapshot: dict | None = None
) -> dict:
    """Builds the versioned `lmao.report/1` JSON report for a saved run.

    Models and questions outside the selection are absent. The keys of an
    excluded part stay, with a null or empty value.

    `judgments` is always a list, so more judges and human reviews can append
    entries without breaking the schema.

    Raises:
        ExportError: For an unknown id or parameter.
    """
    snap = snapshot if snapshot is not None else build_snapshot(store)
    status_row = store.status()
    raw_status = snap["status"]
    run_status = RUN_STOPPED if raw_status == RUN_RUNNING else raw_status
    project = store.project
    candidates_by_id = {c.id: c for c in project.candidates}
    candidate_ids, question_ids = check_selection(project, selection)
    questions = select_results(snap, candidate_ids, question_ids)
    summary_models = {}
    if selection.summary:
        record = summary_record(snap, questions, candidate_ids, selection)
        summary_models = {m["model"]: m for m in record["models"]}
    with_answers = selection.answers or selection.timings or selection.grades
    run_meta = selection.run_meta

    models: list[dict] = []
    for candidate in project.candidates:
        if candidate.id not in candidate_ids:
            continue
        stats = summary_models.get(candidate.label) or summary_models.get(
            candidate.model
        )
        errors = 0
        if stats is not None:
            errors = int(stats.get("errors", 0)) + int(stats.get("judge_errors", 0))
        models.append(
            {
                "label": candidate.label,
                "model": candidate.model,
                "provider": candidate.provider,
                "summary": {
                    "median": stats.get("median") if stats else None,
                    "mean": stats.get("mean") if stats else None,
                    "n": stats.get("n", 0) if stats else 0,
                    "errors": errors,
                }
                if selection.summary
                else None,
            }
        )

    items: list[dict] = []
    for question in questions:
        answers: list[dict] = []
        for entry in question["results"] if with_answers else ():
            candidate = candidates_by_id.get(entry["candidate_id"])
            time_sec = entry.get("time_sec")
            latency_ms = round(time_sec * 1000) if time_sec is not None else None
            entry_status = entry.get("status")
            if entry_status == "generation_error":
                state = "gen_error"
            elif entry_status == "judge_error":
                state = "judge_error"
            elif entry.get("score") is not None:
                state = "graded"
            else:
                state = "answer_ready"
            judgments: list[dict] = []
            if selection.grades:
                judgments = [
                    {
                        "kind": "llm",
                        "judge": j["judge_model"],
                        "score": j["score"],
                        "rationale": j["comment"],
                    }
                    for j in entry["judgments"]
                    if judge_selected(selection, j["judge"])
                ]
                if entry["human_score"] is not None:
                    judgments.append(
                        {
                            "kind": "human",
                            "judge": "human",
                            "score": entry["human_score"],
                            "rationale": "",
                        }
                    )
            answers.append(
                {
                    "label": candidate.label if candidate else entry["model_name"],
                    "model": candidate.model if candidate else entry["model_name"],
                    "text": entry.get("answer") if selection.answers else None,
                    "latency_ms": latency_ms if selection.timings else None,
                    "tokens": entry.get("tokens") if selection.timings else None,
                    "tok_s": entry.get("tps") if selection.timings else None,
                    "state": state,
                    "score": entry.get("score") if selection.grades else None,
                    "disagreement": entry["disagreement"] and selection.grades,
                    "judgments": judgments,
                }
            )
        items.append(
            {
                "id": question["id"],
                "prompt": question.get("question"),
                "reference": (question.get("reference") or {}).get("text")
                if selection.references
                else None,
                "answers": answers,
            }
        )

    return {
        "schema": REPORT_SCHEMA,
        "run": {
            "id": snap["task_id"],
            "status": run_status if run_meta else None,
            "project": status_row["title"] or project.title,
            "started_at": snap["run"]["started_at"] if run_meta else None,
            "finished_at": snap.get("finished_at") if run_meta else None,
            "hosts": snap["run"]["hosts"] if run_meta else [],
        },
        "models": models,
        "items": items,
    }


@dataclass(frozen=True)
class _Prepared:
    """A validated selection and the records it keeps, before any rendering."""

    records: list[dict]  # empty for SQLite
    title: str
    candidate_ids: set
    question_ids: set


def _prepare(store: Store, snapshot: dict, fmt: str, selection: Selection) -> _Prepared:
    """Checks the format and the selection, then builds the records.

    Raises:
        ExportError: For an unknown format, id or parameter.
    """
    if fmt not in FORMATS:
        raise ExportError(f"Unknown format. Use {', '.join(FORMATS)}.")
    project = store.project
    candidate_ids, question_ids = check_selection(project, selection)
    title = store.status()["title"] or project.title
    records = []
    if fmt != "sqlite":
        records = build_records(
            project, snapshot, selection, title, candidate_ids, question_ids
        )
    return _Prepared(records, title or snapshot["task_id"], candidate_ids, question_ids)


def _render(
    store: Store,
    snapshot: dict,
    fmt: str,
    selection: Selection,
    prepared: _Prepared,
    *,
    theme: str = "light",
) -> bytes:
    if fmt == "sqlite":
        return store.dump()
    records = prepared.records
    if fmt == "pdf":
        from .pdf import render_pdf

        return render_pdf(records, selection, prepared.title, theme=theme)
    if fmt == "json":
        text = json.dumps(
            build_report(store, selection, snapshot=snapshot), ensure_ascii=False
        )
        return (text + "\n").encode("utf-8")
    if fmt == "jsonl":
        text = _to_jsonl(records)
    elif fmt == "csv":
        text = _to_csv(records, selection)
    else:
        text = _to_markdown(records, selection, prepared.title)
    return text.encode("utf-8")


def build_export(
    store: Store, fmt: str, selection: Selection, *, theme: str = "light"
) -> Export:
    """Renders the selection of a run.

    Raises:
        ExportError: For an unknown format, id or parameter.
    """
    snapshot = build_snapshot(store)
    prepared = _prepare(store, snapshot, fmt, selection)
    content = _render(store, snapshot, fmt, selection, prepared, theme=theme)
    return Export(content, prepared.records)


# --- the preview ------------------------------------------------------------


def _available(
    project: Project, snapshot: dict, removed_candidates: list[dict]
) -> dict:
    """What a run has to offer: the choices of a selection."""
    questions = snapshot["questions_results"]
    sources = [q["reference"]["source"] for q in questions]
    entries = [entry for q in questions for entry in q["results"]]
    return {
        "judge": {
            "provider": project.judges[0].provider if project.judges else "",
            "model": ", ".join(j.model for j in project.judges),
        },
        "candidates": [
            {"id": c.id, "label": c.label, "provider": c.provider}
            for c in project.candidates
        ],
        "removed_candidates": removed_candidates,
        "questions": [{"id": q.id, "tag": q.tag} for q in project.questions],
        "references": {
            "provided": sources.count("provided"),
            "generated": sources.count("generated"),
        },
        "parameters": run_parameters(project),
        "scoring": project.scoring.as_dict(),
        "results": {
            "answers": len(entries),
            "grades": sum(
                e["judge_model"] is not None or e["human_score"] is not None
                for e in entries
            ),
        },
        "judges": [
            {"id": j.id, "provider": j.provider, "model": j.model}
            for j in project.judges
        ],
        "criteria": bool(project.criteria),
        "execution": project.execution != Execution(),
    }


def _omitted(available: dict, project: Project, selection: Selection) -> list[str]:
    """The parts of the recipe that the run has and the selection leaves out."""

    def fewer(selected, known) -> bool:
        return selected is not None and not set(known) <= set(selected)

    references = available["references"]
    left_out = {
        "judge": not selection.judge,
        "judges": fewer(selection.judges, [j.id for j in project.judges]),
        "candidates": fewer(selection.candidates, [c.id for c in project.candidates]),
        "questions": fewer(selection.questions, [q.id for q in project.questions]),
        "criteria": available["criteria"] and not selection.criteria,
        "references": any(references.values()) and not selection.references,
        "parameters": fewer(
            selection.parameters,
            [p["name"] for p in available["parameters"] if p["used_by"]],
        ),
        "scoring": project.scoring != Scoring.default() and not selection.scoring,
        "execution": available["execution"] and not selection.execution,
    }
    return [name for name, missing in left_out.items() if missing]


def _check_runnable(content: bytes) -> dict:
    """Checks both whether the file imports into Setup and whether it is a full
    runnable project."""
    text = content.decode("utf-8")
    try:
        partial = parse_project_partial(text)
        partial_form_of(partial, {})
    except ProjectError as e:
        return {"runnable": False, "importable": False, "reason": e.message}
    if not partial.has_content:
        return {
            "runnable": False,
            "importable": False,
            "reason": "the file has no project records.",
        }
    fits = len(text) <= MAX_PROJECT_CHARS and len(content) <= MAX_PROJECT_BYTES
    try:
        form_of(parse_project(text), {})
    except ProjectError as e:
        reason = e.message if fits else "the file is too large for the setup import."
        return {"runnable": False, "importable": fits, "reason": reason}
    reason = None if fits else "the file is too large for the setup import."
    return {"runnable": True, "importable": fits, "reason": reason}


def _head(text: str) -> tuple[str, bool]:
    lines = text.split("\n", PREVIEW_LINES)
    head = "\n".join(lines[:PREVIEW_LINES])[:PREVIEW_CHARS]
    return head, len(head) < len(text.rstrip("\n"))


def _notes(
    fmt: str, selection: Selection, candidate_ids: set, question_ids: set
) -> list[str]:
    if fmt == "sqlite":
        notes = [
            "the whole run file: it also keeps replaced results, removed "
            "candidates and the addresses of the providers."
        ]
        if selection != Selection():
            notes.append("the selection does not apply to sqlite.")
        return notes
    notes = []
    wants_results = (
        selection.timings
        or selection.answers
        or selection.grades
        or selection.summary
        or selection.judge_summary
    )
    if wants_results:
        if not candidate_ids and not question_ids:
            notes.append(
                "no candidates or questions selected in scope: results are empty."
            )
        elif not candidate_ids:
            notes.append("no candidates selected in scope: results are empty.")
        elif not question_ids:
            notes.append("no questions selected in scope: results are empty.")
    if fmt == "csv" and (selection.answers or selection.grades or selection.timings):
        if selection.summary:
            notes.append("csv holds the result rows: the summary is not in it.")
    return notes


def preview_export(store: Store, fmt: str, selection: Selection) -> dict:
    """Describes an export without sending it.

    A PDF is not rendered: its preview is a manifest of the sections.

    Returns:
        dict: format, bytes (exact size, None for pdf), preview (the first
            lines, None for sqlite), truncated, tables (row counts, sqlite only),
            counts, check (runnable, importable and reason; jsonl only), omitted,
            notes, available and presets.

    Raises:
        ExportError: As `build_export`.
    """
    snapshot = build_snapshot(store)
    prepared = _prepare(store, snapshot, fmt, selection)
    content = (
        None if fmt == "pdf" else _render(store, snapshot, fmt, selection, prepared)
    )
    project = store.project
    available = _available(project, snapshot, store.removed_candidates())

    if fmt == "sqlite":
        head, truncated, tables = None, False, store.table_counts()
        counts = {
            "questions": len(project.questions),
            "candidates": len(project.candidates),
        }
    elif fmt == "pdf":
        from .pdf import pdf_manifest

        head = pdf_manifest(prepared.records, selection, prepared.title)
        truncated = False
        tables = None
        groups = group_records(prepared.records)
        counts = {
            f"{kind}s": len(groups[kind])
            for kind in ("question", "candidate", "answer", "grade")
        }
    else:
        head, truncated = _head(content.decode("utf-8"))
        tables = None
        groups = group_records(prepared.records)
        counts = {
            f"{kind}s": len(groups[kind])
            for kind in ("question", "candidate", "answer", "grade")
        }

    return {
        "format": fmt,
        "bytes": None if content is None else len(content),
        "preview": head,
        "truncated": truncated,
        "tables": tables,
        "counts": counts,
        "check": _check_runnable(content) if fmt == "jsonl" else None,
        "omitted": [] if fmt == "sqlite" else _omitted(available, project, selection),
        "notes": _notes(fmt, selection, prepared.candidate_ids, prepared.question_ids),
        "available": available,
        "presets": PRESETS,
    }
