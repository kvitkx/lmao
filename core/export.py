"""Export of a saved run: a selection of its data as JSONL, CSV, Markdown, SQLite or PDF.

No HTTP and no network: a caller gives a `Store` and a `Selection`. The text
formats render one list of records, so they cannot disagree about what was
selected. The recipe records are the ones of a project file (`core.project`);
the result records (`RESULT_TYPES`) are skipped when such a file is read.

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
from dataclasses import dataclass, fields, replace

from .checkpoint import RUN_COMPLETED, RUN_RUNNING, RUN_STOPPED
from .edits import with_candidates
from .project import (
    MAX_PROJECT_BYTES,
    MAX_PROJECT_CHARS,
    Execution,
    Project,
    ProjectError,
    Scoring,
    form_of,
    parse_project,
    parse_project_partial,
    partial_form_of,
    portable,
    resolved_params,
    to_records,
)
from .scoring import BYTES_PER_GB, recommend, summarize_questions
from .settings import param_specs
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
PARAMETERS = tuple(param_specs())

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

_TIMINGS = ("tps", "cps", "time_sec", "tokens", "chars")
_ANSWER_TEXT_FIELDS = ("answer", "truncated", "done_reason", "error")
_GRADE_FIELDS = ("category", "score", "comment", "judge_provider", "judge_model")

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


class ExportError(ValueError):
    """Raised when a selection cannot be exported. The text is for the user."""


@dataclass(frozen=True)
class Selection:
    """What to export. The default is everything.

    Attributes:
        candidates, questions (tuple | None): The ids to keep; None keeps all.
            They choose both the recipe records and the results.
        parameters (tuple | None): Names of generation parameters; None keeps all.
        extra_models (tuple): Models that are not candidates of the run, added to
            the recipe on the provider and with the parameters of the others.
    """

    judge: bool = True
    criteria: bool = True
    references: bool = True
    scoring: bool = True
    execution: bool = True
    run_meta: bool = True
    timings: bool = True
    answers: bool = True
    grades: bool = True
    summary: bool = True
    judge_summary: bool = True
    candidates: tuple[str, ...] | None = None
    questions: tuple[str, ...] | None = None
    parameters: tuple[str, ...] | None = None
    extra_models: tuple[str, ...] = ()


_FLAGS = frozenset(f.name for f in fields(Selection) if f.type is bool)
_LISTS = frozenset(f.name for f in fields(Selection)) - _FLAGS


@dataclass(frozen=True)
class Export:
    """A finished export. `records` is empty for SQLite."""

    content: bytes
    records: list[dict]


def parse_selection(include: object) -> Selection:
    """Reads the `include` object of a request. A key that is missing is included.

    Raises:
        ExportError: For an unknown key or a value of the wrong type.
    """
    if include is None:
        return Selection()
    if not isinstance(include, dict):
        raise ExportError("Field 'include' must be an object.")
    values = {}
    for key, value in include.items():
        if key in _FLAGS:
            if not isinstance(value, bool):
                raise ExportError(f"'{key}' must be a boolean.")
        elif key in _LISTS:
            if value is None:
                continue
            if not isinstance(value, list) or not all(
                isinstance(item, str) for item in value
            ):
                raise ExportError(f"'{key}' must be a list of strings.")
            value = tuple(dict.fromkeys(value))
        else:
            raise ExportError(f"unknown section '{key}'.")
        values[key] = value
    return Selection(**values)


def _chosen(selected: tuple | None, known: list | tuple, name: str) -> set:
    """The selected ids, checked against the ones that exist."""
    if selected is None:
        return set(known)
    unknown = sorted(set(selected) - set(known))
    if unknown:
        raise ExportError(f"unknown {name} '{unknown[0]}'.")
    return set(selected)


# --- records ----------------------------------------------------------------


def _recipe_records(
    project: Project,
    references: dict,
    selection: Selection,
    title: str,
    candidate_ids: set,
    question_ids: set,
) -> list[dict]:
    """The project file of the selection, as records."""
    if selection.extra_models:
        before = {c.id for c in project.candidates}
        try:
            project = with_candidates(project, selection.extra_models, set())
        except ProjectError as e:
            raise ExportError(e.message) from None
        candidate_ids = candidate_ids | ({c.id for c in project.candidates} - before)

    def params(values: dict) -> dict:
        if selection.parameters is None:
            return values
        return {k: v for k, v in values.items() if k in selection.parameters}

    candidates = tuple(
        replace(c, params=params(c.params))
        for c in project.candidates
        if c.id in candidate_ids
    )
    used = {c.provider for c in candidates}
    if selection.judge:
        used.add(project.judge.provider)

    trimmed = replace(
        project,
        title=title,
        providers=tuple(p for p in project.providers if p.id in used),
        params=params(project.params),
        judge=replace(project.judge, params=params(project.judge.params)),
        candidates=candidates,
        criteria=project.criteria if selection.criteria else "",
        questions=tuple(
            replace(q, reference=references[q.id] if selection.references else None)
            for q in project.questions
            if q.id in question_ids
        ),
        execution=project.execution if selection.execution else Execution(),
    )
    # If parameters were selected but judge/candidates are excluded (or only
    # set them locally), keep a standalone params record with resolved values.
    params_extra: dict = {}
    if selection.parameters is None or selection.parameters:
        wanted = (
            set(PARAMETERS)
            if selection.parameters is None
            else set(selection.parameters)
        )
        already = set(trimmed.params)
        if selection.judge:
            already |= set(trimmed.judge.params)
        for c in candidates:
            already |= set(c.params)
        for row in _parameters(project):
            if row["name"] in wanted and row["used_by"] and row["name"] not in already:
                params_extra[row["name"]] = row["value"]
    if params_extra:
        trimmed = replace(trimmed, params={**trimmed.params, **params_extra})

    # `portable` looks at the providers that are left, so it goes last.
    records = to_records(portable(trimmed))
    skipped = {name for name in ("judge", "scoring") if not getattr(selection, name)}
    return [record for record in records if record["type"] not in skipped]


def _summary_record(
    snapshot: dict, questions: list, candidate_ids: set, selection: Selection
) -> dict:
    """The stored summary. For a part of the run the numbers are counted again
    and the judge's text, which retells the whole run, is left out."""
    ids = snapshot["candidate_ids"]
    partial = len(candidate_ids) < len(ids) or len(questions) < len(
        snapshot["questions_results"]
    )
    summary = snapshot["summary"]
    record: dict = {"type": "summary", "partial": partial}
    if selection.summary:
        if partial:
            labels = [
                label
                for label, candidate_id in zip(snapshot["candidates"], ids)
                if candidate_id in candidate_ids
            ]
            known = {m["model"]: m for m in summary["models"]}
            footprints = {
                label: {
                    name: known.get(label, {}).get(name)
                    for name in ("size_bytes", "memory_bytes", "vram_bytes")
                }
                for label in labels
            }
            limits = snapshot["thresholds"]
            stats = summarize_questions(questions, labels, footprints, limits)
            record["thresholds"] = limits
            record["models"] = stats
            record["recommendation"] = recommend(stats, limits)
        else:
            record["thresholds"] = snapshot["thresholds"]
            record["models"] = summary["models"]
            record["recommendation"] = summary["recommendation"]
    if selection.judge_summary:
        record["text"] = "" if partial else summary["text"]
    elif selection.summary:
        record["text"] = ""
    return record


def _result_records(
    project: Project,
    snapshot: dict,
    selection: Selection,
    candidate_ids: set,
    question_ids: set,
) -> list[dict]:
    has_any = (
        selection.run_meta
        or selection.timings
        or selection.answers
        or selection.grades
        or selection.summary
        or selection.judge_summary
    )
    if not has_any:
        return []
    questions = [
        {
            **question,
            "results": [
                entry
                for entry in question["results"]
                if entry["candidate_id"] in candidate_ids
            ],
        }
        for question in snapshot["questions_results"]
        if question["id"] in question_ids
    ]
    models = {
        (c.provider, c.model) for c in project.candidates if c.id in candidate_ids
    }
    status = snapshot["status"]
    run = snapshot["run"]
    records: list[dict] = []
    if selection.run_meta:
        records.append(
            {
                "type": "run",
                "task_id": snapshot["task_id"],
                # A saved run that says "running" belongs to a server that died.
                "status": RUN_STOPPED if status == RUN_RUNNING else status,
                "mode": snapshot["mode"],
                "finished_at": snapshot["finished_at"],
                **run,
                "models": [
                    m for m in run["models"] if (m["provider"], m["model"]) in models
                ],
            }
        )

    answers, grades = [], []
    answer_fields = (
        *(_ANSWER_TEXT_FIELDS if selection.answers else ()),
        *(_TIMINGS if selection.timings else ()),
    )
    for question in questions:
        for entry in question["results"]:
            slot = {
                "question": question["id"],
                "candidate": entry["candidate_id"],
                "model": entry["model_name"],
            }
            judge_failed = entry["status"] == "judge_error"
            if selection.answers or selection.timings:
                record = {"type": "answer", **slot}
                record["status"] = entry["status"]
                record.update({name: entry[name] for name in answer_fields})
                if judge_failed:
                    # The snapshot reports the failed grade on the answer.
                    record["status"] = "truncated" if entry["truncated"] else "ok"
                    if selection.answers:
                        record["error"] = None
                answers.append(record)
            if selection.grades and entry["judge_model"] is not None:
                record = {"type": "grade", **slot}
                record["status"] = "judge_error" if judge_failed else "ok"
                record.update({name: entry[name] for name in _GRADE_FIELDS})
                record["error"] = entry["error"] if judge_failed else None
                grades.append(record)

    records += answers + grades
    if selection.summary or selection.judge_summary:
        records.append(_summary_record(snapshot, questions, candidate_ids, selection))
    return records


def group_records(records: list[dict]) -> dict[str, list[dict]]:
    """Groups export records by their `type` field."""
    groups: dict[str, list[dict]] = defaultdict(list)
    for record in records:
        groups[record["type"]].append(record)
    return groups


def merge_slots(groups: dict[str, list[dict]]) -> dict[tuple[str, str], dict]:
    """The answer and the grade of each (question, candidate), merged."""
    slots: dict[tuple[str, str], dict] = {}
    for kind in ("answer", "grade"):
        for record in groups[kind]:
            row = slots.setdefault((record["question"], record["candidate"]), {})
            failed = record.get("status") == "judge_error"
            for key, value in record.items():
                if key == "status" and kind == "grade" and "status" in row:
                    if not failed:
                        continue
                elif key == "error" and value is None:
                    row.setdefault(key, None)
                    continue
                row[key] = value
    return slots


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
    columns = [
        "question",
        "tag",
        "model",
        *(("score", "category") if selection.grades else ()),
        "status",
        *(_TIMINGS if selection.timings else ()),
        *(("comment",) if selection.grades else ()),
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
    if slot.get("truncated"):
        status += " · truncated"

    blocks = [f"#### {_line(slot['model'])}", status]
    if slot.get("error"):
        blocks.append(_quote(f"Error: {slot['error']}"))
    if slot.get("comment"):
        blocks.append(_quote(slot["comment"]))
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


def _check_selection(project: Project, selection: Selection) -> tuple[set, set]:
    _chosen(selection.parameters, PARAMETERS, "parameter")
    return (
        _chosen(selection.candidates, [c.id for c in project.candidates], "candidate"),
        _chosen(selection.questions, [q.id for q in project.questions], "question"),
    )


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


def build_report(store: Store, *, snapshot: dict | None = None) -> dict:
    """Builds the versioned `lmao.report/1` JSON report for a saved run.

    `judgments` is always a list so multi-judge (`feat/multi-judge`) and human
    control reviews can append entries without breaking the schema.
    """
    snap = snapshot if snapshot is not None else store.snapshot()
    status_row = store.status()
    raw_status = snap["status"]
    run_status = RUN_STOPPED if raw_status == RUN_RUNNING else raw_status
    project = store.project
    candidates_by_id = {c.id: c for c in project.candidates}
    summary = snap.get("summary") or {}
    summary_models = {m["model"]: m for m in summary.get("models", [])}

    models: list[dict] = []
    for candidate in project.candidates:
        stats = summary_models.get(candidate.label) or summary_models.get(
            candidate.model
        )
        errors = 0
        if stats is not None:
            errors = int(stats.get("gen_errors", 0)) + int(stats.get("judge_errors", 0))
        models.append(
            {
                "label": candidate.label,
                "model": candidate.model,
                "provider": candidate.provider,
                "summary": {
                    "median": stats.get("median") if stats else None,
                    "mean": stats.get("mean") if stats else None,
                    "n": stats.get("graded", 0) if stats else 0,
                    "errors": errors,
                },
            }
        )

    items: list[dict] = []
    for question in snap["questions_results"]:
        answers: list[dict] = []
        for entry in question["results"]:
            candidate = candidates_by_id.get(entry["candidate_id"])
            time_sec = entry.get("time_sec")
            latency_ms = round(time_sec * 1000) if time_sec is not None else None
            entry_status = entry.get("status")
            if entry_status == "generation_error":
                state = "gen_error"
            elif entry_status == "judge_error":
                state = "judge_error"
            elif entry.get("judge_model") is not None:
                state = "graded"
            else:
                state = "answer_ready"
            judgments: list[dict] = []
            if entry.get("judge_model") is not None:
                judgments.append(
                    {
                        "judge": entry["judge_model"],
                        "score": entry.get("score"),
                        "rationale": entry.get("comment"),
                    }
                )
            answers.append(
                {
                    "label": candidate.label if candidate else entry["model_name"],
                    "model": candidate.model if candidate else entry["model_name"],
                    "text": entry.get("answer"),
                    "latency_ms": latency_ms,
                    "tokens": entry.get("tokens"),
                    "tok_s": entry.get("tps"),
                    "state": state,
                    "judgments": judgments,
                }
            )
        items.append(
            {
                "id": question["id"],
                "prompt": question.get("question"),
                "reference": (question.get("reference") or {}).get("text"),
                "answers": answers,
            }
        )

    return {
        "schema": REPORT_SCHEMA,
        "run": {
            "id": snap["task_id"],
            "status": run_status,
            "project": status_row["title"] or project.title,
            "started_at": status_row.get("started_at"),
            "finished_at": snap.get("finished_at"),
        },
        "models": models,
        "items": items,
    }


def _render(
    store: Store,
    snapshot: dict,
    fmt: str,
    selection: Selection,
    *,
    theme: str = "light",
) -> Export:
    if fmt not in FORMATS:
        raise ExportError(f"Unknown format. Use {', '.join(FORMATS)}.")
    project = store.project
    candidate_ids, question_ids = _check_selection(project, selection)
    if fmt == "sqlite":
        return Export(store.dump(), [])

    title = store.status()["title"] or project.title
    references = {
        q["id"]: q["reference"]["text"] for q in snapshot["questions_results"]
    }
    records = _recipe_records(
        project, references, selection, title, candidate_ids, question_ids
    ) + _result_records(project, snapshot, selection, candidate_ids, question_ids)

    report_title = title or snapshot["task_id"]
    if fmt == "pdf":
        from .pdf import render_pdf

        return Export(
            render_pdf(records, selection, report_title, theme=theme), records
        )
    if fmt == "json":
        text = json.dumps(build_report(store, snapshot=snapshot), ensure_ascii=False)
        return Export((text + "\n").encode("utf-8"), records)
    if fmt == "jsonl":
        text = _to_jsonl(records)
    elif fmt == "csv":
        text = _to_csv(records, selection)
    else:
        text = _to_markdown(records, selection, report_title)
    return Export(text.encode("utf-8"), records)


def build_export(
    store: Store, fmt: str, selection: Selection, *, theme: str = "light"
) -> Export:
    """Renders the selection of a run.

    Raises:
        ExportError: For an unknown format, id or parameter.
    """
    return _render(store, store.snapshot(), fmt, selection, theme=theme)


# --- the preview ------------------------------------------------------------


def _parameters(project: Project) -> list[dict]:
    """Every generation parameter with the value the run used (None: the model's
    own default) and who used it."""
    judge = resolved_params(project, project.judge)
    candidates = [resolved_params(project, c) for c in project.candidates]
    rows = []
    for name in PARAMETERS:
        used_by = []
        if name in judge:
            used_by.append("judge")
        if any(name in c for c in candidates):
            used_by.append("candidates")
        value = judge.get(name, next((c[name] for c in candidates if name in c), None))
        rows.append({"name": name, "value": value, "used_by": used_by})
    return rows


def _available(
    project: Project, snapshot: dict, removed_candidates: list[dict]
) -> dict:
    """What a run has to offer: the choices of a selection."""
    questions = snapshot["questions_results"]
    sources = [q["reference"]["source"] for q in questions]
    entries = [entry for q in questions for entry in q["results"]]
    return {
        "judge": {"provider": project.judge.provider, "model": project.judge.model},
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
        "parameters": _parameters(project),
        "scoring": project.scoring.as_dict(),
        "results": {
            "answers": len(entries),
            "grades": sum(e["judge_model"] is not None for e in entries),
        },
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

    Returns:
        dict: format, bytes (exact size), preview (the first lines, None for
            sqlite), truncated, tables (row counts, sqlite only), counts,
            check (runnable, importable and reason; jsonl only), omitted, notes,
            available and presets.

    Raises:
        ExportError: As `build_export`.
    """
    snapshot = store.snapshot()
    export = _render(store, snapshot, fmt, selection)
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

        report_title = store.status()["title"] or project.title or snapshot["task_id"]
        head = pdf_manifest(export.records, selection, report_title)
        truncated = False
        tables = None
        groups = group_records(export.records)
        counts = {
            f"{kind}s": len(groups[kind])
            for kind in ("question", "candidate", "answer", "grade")
        }
    else:
        head, truncated = _head(export.content.decode("utf-8"))
        tables = None
        groups = group_records(export.records)
        counts = {
            f"{kind}s": len(groups[kind])
            for kind in ("question", "candidate", "answer", "grade")
        }

    candidate_ids, question_ids = _check_selection(project, selection)
    return {
        "format": fmt,
        "bytes": len(export.content),
        "preview": head,
        "truncated": truncated,
        "tables": tables,
        "counts": counts,
        "check": _check_runnable(export.content) if fmt == "jsonl" else None,
        "omitted": [] if fmt == "sqlite" else _omitted(available, project, selection),
        "notes": _notes(fmt, selection, candidate_ids, question_ids),
        "available": available,
        "presets": PRESETS,
    }
