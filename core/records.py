"""The records of a saved run: what a selection keeps, as a list of dicts.

Every export format renders these records (`core.export`, `core.pdf`), so they
cannot disagree about what was selected. The recipe records are the ones of a
project file (`core.project`); the result records (`RESULT_TYPES`) are skipped
when such a file is read.
"""

from collections import defaultdict
from dataclasses import dataclass, fields, replace

from .checkpoint import RUN_RUNNING, RUN_STOPPED
from .edits import with_candidates
from .errors import ExportError
from .project import (
    Execution,
    Project,
    ProjectError,
    portable,
    resolved_params,
    to_records,
)
from .scoring import HUMAN_OVERRIDE, recommend, summarize_questions
from .settings import param_specs

PARAMETERS = tuple(param_specs())
TIMINGS = ("tps", "cps", "time_sec", "tokens", "chars")
_ANSWER_TEXT_FIELDS = ("answer", "truncated", "done_reason", "error")
_GRADE_FIELDS = (
    "judge",
    "status",
    "category",
    "score",
    "comment",
    "error",
    "judge_provider",
    "judge_model",
)
_VERDICT_FIELDS = ("category", "score", "disagreement")


@dataclass(frozen=True)
class Selection:
    """What to export. The default is everything.

    Attributes:
        candidates, questions (tuple | None): The ids to keep; None keeps all.
            They choose both the recipe records and the results.
        parameters (tuple | None): Names of generation parameters; None keeps all.
        judges (tuple | None): The ids of the judges to keep; None keeps all. It
            filters the recipe and the single grades. The final scores stay.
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
    judges: tuple[str, ...] | None = None
    extra_models: tuple[str, ...] = ()


_FLAGS = frozenset(f.name for f in fields(Selection) if f.type is bool)
_LISTS = frozenset(f.name for f in fields(Selection)) - _FLAGS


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


def check_selection(project: Project, selection: Selection) -> tuple[set, set]:
    """The candidate and question ids of a selection.

    Raises:
        ExportError: For an unknown parameter or id.
    """
    _chosen(selection.parameters, PARAMETERS, "parameter")
    _chosen(selection.judges, [j.id for j in project.judges], "judge")
    return (
        _chosen(selection.candidates, [c.id for c in project.candidates], "candidate"),
        _chosen(selection.questions, [q.id for q in project.questions], "question"),
    )


# --- records ----------------------------------------------------------------


def run_parameters(project: Project) -> list[dict]:
    """Every generation parameter with the value the run used (None: the model's
    own default) and who used it."""
    judge: dict = {}
    for one in reversed(project.judges):  # the first judge wins
        judge.update(resolved_params(project, one))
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
        used.update(j.provider for j in project.judges)

    trimmed = replace(
        project,
        title=title,
        providers=tuple(p for p in project.providers if p.id in used),
        params=params(project.params),
        judges=tuple(replace(j, params=params(j.params)) for j in project.judges),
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
            for one in trimmed.judges:
                already |= set(one.params)
        for c in candidates:
            already |= set(c.params)
        for row in run_parameters(project):
            if row["name"] in wanted and row["used_by"] and row["name"] not in already:
                params_extra[row["name"]] = row["value"]
    if params_extra:
        trimmed = replace(trimmed, params={**trimmed.params, **params_extra})

    if selection.judges is not None:
        trimmed = _with_selected_judges(trimmed, selection)

    # `portable` looks at the providers that are left, so it goes last.
    records = to_records(portable(trimmed))
    skipped = {name for name in ("judge", "scoring") if not getattr(selection, name)}
    if "judge" in skipped:
        skipped.add("judging")  # it names the judge
    return [record for record in records if record["type"] not in skipped]


def _with_selected_judges(project: Project, selection: Selection) -> Project:
    """The project with the selected judges. A role of a left out judge goes
    off, and a provider that nothing else uses goes with it."""
    judges = tuple(j for j in project.judges if judge_selected(selection, j.id))
    ids = {j.id for j in judges}
    used = {*(j.provider for j in judges), *(c.provider for c in project.candidates)}
    reference, summary = project.reference_judge, project.summary_judge
    return replace(
        project,
        judges=judges,
        reference_judge=reference if reference in ids else None,
        summary_judge=summary if summary in ids else None,
        providers=tuple(p for p in project.providers if p.id in used),
    )


def select_results(snapshot: dict, candidate_ids: set, question_ids: set) -> list[dict]:
    """The selected questions, each with the results of the selected candidates."""
    return [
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


def summary_record(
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
            human = snapshot["human"]
            stats = summarize_questions(
                questions,
                labels,
                footprints,
                limits,
                human_mode=human["mode"] if human else HUMAN_OVERRIDE,
                gradeable=None
                if snapshot["judges"]
                else set(human["question_ids"] if human else ()),
            )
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


def judge_selected(selection: Selection, judge_id: str) -> bool:
    return selection.judges is None or judge_id in selection.judges


def _grade_records(slot: dict, entry: dict, selection: Selection) -> list[dict]:
    """One record for each grade of an answer: the judges, then the human."""
    records = [
        {
            "type": "grade",
            **slot,
            "kind": "llm",
            **{name: judgment[name] for name in _GRADE_FIELDS},
        }
        for judgment in entry["judgments"]
        if judge_selected(selection, judgment["judge"])
    ]
    if entry["human_score"] is not None:
        records.append(
            {
                "type": "grade",
                **slot,
                "kind": "human",
                "status": "ok",
                "score": entry["human_score"],
            }
        )
    return records


def _verdict_record(slot: dict, entry: dict) -> dict:
    """The final score of an answer. It covers every judge, also the ones that
    the selection leaves out."""
    return {
        "type": "verdict",
        **slot,
        "status": "judge_error" if entry["status"] == "judge_error" else "ok",
        **{name: entry[name] for name in _VERDICT_FIELDS},
        "graded": sum(j["status"] == "ok" for j in entry["judgments"]),
        "judges": len(entry["judgments"]),
    }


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
    questions = select_results(snapshot, candidate_ids, question_ids)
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

    answers, grades, verdicts = [], [], []
    answer_fields = (
        *(_ANSWER_TEXT_FIELDS if selection.answers else ()),
        *(TIMINGS if selection.timings else ()),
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
            if selection.grades:
                grades += _grade_records(slot, entry, selection)
                if entry["judgments"] or entry["human_score"] is not None:
                    verdicts.append(_verdict_record(slot, entry))

    records += answers + grades + verdicts
    if selection.summary or selection.judge_summary:
        records.append(summary_record(snapshot, questions, candidate_ids, selection))
    return records


def build_records(
    project: Project,
    snapshot: dict,
    selection: Selection,
    title: str,
    candidate_ids: set,
    question_ids: set,
) -> list[dict]:
    """The recipe records of the selection, then its result records.

    Args:
        candidate_ids, question_ids (set): The result of `check_selection`.

    Raises:
        ExportError: If an extra model cannot be added to the recipe.
    """
    references = {
        q["id"]: q["reference"]["text"] for q in snapshot["questions_results"]
    }
    return _recipe_records(
        project, references, selection, title, candidate_ids, question_ids
    ) + _result_records(project, snapshot, selection, candidate_ids, question_ids)


def grade_notes(slot: dict) -> list[str]:
    """What the graders of a row wrote, one text each. The comment of a single
    judge stands alone; else each text names its grader."""
    grades = slot.get("judgments", [])
    if len(grades) == 1 and grades[0]["kind"] == "llm":
        return [grades[0]["comment"]] if grades[0]["comment"] else []
    notes = []
    for grade in grades:
        if grade["kind"] == "human":
            notes.append(f"human: score {grade['score']}")
            continue
        head = f"{grade['judge']} ({grade['judge_model']})"
        if grade["status"] == "ok":
            notes.append(f"{head}: score {grade['score']}. {grade['comment']}".strip())
        else:
            notes.append(f"{head}: failed, {grade['error']}")
    return notes


def group_records(records: list[dict]) -> dict[str, list[dict]]:
    """Groups export records by their `type` field."""
    groups: dict[str, list[dict]] = defaultdict(list)
    for record in records:
        groups[record["type"]].append(record)
    return groups


def merge_slots(groups: dict[str, list[dict]]) -> dict[tuple[str, str], dict]:
    """One row for each (question, candidate): the answer, its grades and the
    final score.

    A row with grades has `judgments`, the `grade` records of the slot: the
    judges (`kind` "llm"), then the human (`kind` "human"). Its `score`,
    `category`, `disagreement`, `graded` and `judges` come from the `verdict`.
    The `status` is the one of the answer, or `judge_error` when no judge and no
    human gave a score; `error` then tells why.
    """
    slots: dict[tuple[str, str], dict] = {}
    for record in groups["answer"]:
        slots[record["question"], record["candidate"]] = {
            k: v for k, v in record.items() if k != "type"
        }

    def slot_of(record: dict) -> dict:
        key = record["question"], record["candidate"]
        names = ("question", "candidate", "model")
        return slots.setdefault(key, {name: record[name] for name in names})

    for record in groups["grade"]:
        slot_of(record).setdefault("judgments", []).append(record)
    for record in groups["verdict"]:
        row = slot_of(record)
        row.update({name: record[name] for name in _VERDICT_FIELDS})
        row.update(graded=record["graded"], judges=record["judges"])
        if record["status"] == "judge_error":
            row["status"] = "judge_error"
            row["error"] = next(
                (j["error"] for j in row.get("judgments", []) if j.get("error")),
                row.get("error"),
            )
        else:
            row.setdefault("status", "ok")
    return slots
