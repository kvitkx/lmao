"""The project file: the definition of a whole run, as typed JSONL.

One JSON object per line. Line 1 is the header {"type": "lmao", "format": 2};
every other line is a record that maps to one section of the setup form:
`provider`, `judge`, `judging`, `candidate` (one per model), `criteria`, `question` (one
per line), `params`, `scoring` and `execution`. Records may come in any order
and refer to each other by id. An unknown field is an error, except fields that
start with `x-`: they are ignored (keep the original bytes of the file if they
must survive). Result records (`RESULT_TYPES`, written by `core.records`) are
skipped too: a file with results reads as the run it describes.

The file says what to run. Nothing about one execution is in it (run id, start
time, versions): that belongs to the run. A secret is never in it: a provider
names the environment variable that holds its key.

The hashes (see `layer_hashes`) cover what changes a result and nothing else:
renaming a provider, moving it to another URL or changing the number of workers
leaves them as they are.

Pure module: no I/O and no model calls. Callers read and write the file as
UTF-8 text.
"""

import hashlib
import json
import math
import re
from dataclasses import asdict, dataclass, field, replace
from typing import Self

from .fields import InvalidField, normalize_url
from .kinds import PROVIDER_KINDS
from .prompts import (
    GRADE_SCHEMA,
    GRADER_SYSTEM,
    REFERENCE_SYSTEM,
    build_answer_prompt,
    build_grading_prompt,
)
from .scoring import HUMAN_MODES, HUMAN_OVERRIDE, thresholds
from .settings import (
    SCOPE_EXECUTION,
    Setting,
    get_setting,
    param_specs,
)

FORMAT = 2
X_PREFIX = "x-"
# A spec may only name variables with this prefix, so it cannot read the
# environment in general (AWS keys, tokens of other tools).
SECRET_PREFIX = "LMAO_SECRET_"

MAX_QUESTIONS = 10_000
MAX_CANDIDATES = 1_000
MAX_JUDGES = 16
MAX_TEXT_CHARS = 200_000
MAX_NAME_CHARS = 200
# The largest file the setup import takes.
MAX_PROJECT_CHARS = 2_000_000
MAX_PROJECT_BYTES = 2 * 1024 * 1024  # PROJECT_MAX_BYTES in frontend/project.ts
# Records of an export that are not part of the definition.
RESULT_TYPES = frozenset({"run", "answer", "grade", "verdict", "summary"})

_ID_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_ENV_RE = re.compile(rf"{SECRET_PREFIX}[A-Z0-9_]+")


class ProjectError(ValueError):
    """Raised when a project file or a payload cannot become a project.

    Attributes:
        message (str): What is wrong.
        line (int | None): The line of the file, or None for a problem of the
            file as a whole.
    """

    def __init__(self, message: str, line: int | None = None):
        super().__init__(f"line {line}: {message}" if line else message)
        self.message = message
        self.line = line


# --- the project ------------------------------------------------------------


@dataclass(frozen=True)
class Provider:
    """Where a model runs. The key is never here, only the name of its variable."""

    id: str
    kind: str
    base_url: str | None = None
    auth_env: str | None = None


@dataclass(frozen=True)
class Judge:
    id: str
    provider: str
    model: str
    params: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Candidate:
    """One model on one provider. The id is not the model name: the same weights
    on two engines, or at two context lengths, are two candidates."""

    id: str
    provider: str
    model: str
    label: str
    params: dict = field(default_factory=dict)
    backend_options: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Question:
    id: str
    question: str
    tag: str = ""
    specific_rationale: str = ""
    reference: str | None = None


@dataclass(frozen=True)
class Scoring:
    """How the answers are counted. Same names as `scoring.thresholds()`."""

    pass_min_score: int
    critical_below: int
    pass_rate: float
    min_questions: int

    @classmethod
    def default(cls) -> Self:
        return cls(**thresholds())

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class Execution:
    """How a run is carried out. Never part of a hash. None: not set."""

    workers: int | None = None
    timeout_s: int | None = None
    retries: int | None = None


@dataclass(frozen=True)
class HumanReview:
    """The blind control sample.

    Attributes:
        percent (float): The share of the questions a human grades, for every
            candidate.
        mode (str): `override` or `equal_judge`, see `scoring.combine_grades`.
    """

    percent: float
    mode: str = HUMAN_OVERRIDE

    def sample_size(self, questions: int) -> int:
        """The questions in the sample, rounded up. The first rounding removes
        float noise: 7% of 100 is 7, not 8."""
        return min(questions, math.ceil(round(self.percent * questions / 100, 9)))


@dataclass(frozen=True)
class PartialProject:
    """A validated subset of a project file. Any section may be omitted."""

    title: str
    providers: tuple[Provider, ...]
    params: dict
    judges: tuple[Judge, ...]
    candidates: tuple[Candidate, ...]
    criteria: str | None
    scoring: Scoring | None
    questions: tuple[Question, ...]
    execution: Execution | None
    reference_judge: str | None = None
    summary_judge: str | None = None
    human: "HumanReview | None" = None

    @property
    def has_content(self) -> bool:
        return bool(
            self.providers
            or self.params
            or self.judges
            or self.candidates
            or self.criteria is not None
            or self.scoring is not None
            or self.questions
            or self.execution is not None
            or self.reference_judge is not None
            or self.summary_judge is not None
            or self.human is not None
        )

    @property
    def is_complete(self) -> bool:
        return bool(self.candidates) and bool(self.questions)


@dataclass(frozen=True)
class Project:
    """A whole run, as it was defined.

    Attributes:
        params (dict): Defaults for every call; a judge or a candidate overrides
            them with its own `params`.
        judges (tuple): Every judge grades every answer. Without one the run only
            measures speed.
        reference_judge (str | None): The id of the judge that writes missing
            references. None turns generation off.
        summary_judge (str | None): The id of the judge that writes the summary.
            None turns the summary off.
        human (HumanReview | None): The blind control sample a human grades.
    """

    title: str
    providers: tuple[Provider, ...]
    params: dict
    judges: tuple[Judge, ...]
    candidates: tuple[Candidate, ...]
    criteria: str
    scoring: Scoring
    questions: tuple[Question, ...]
    execution: Execution
    reference_judge: str | None = None
    summary_judge: str | None = None
    human: "HumanReview | None" = None

    def provider(self, provider_id: str) -> Provider:
        for provider in self.providers:
            if provider.id == provider_id:
                return provider
        raise KeyError(provider_id)

    def judge_by_id(self, judge_id: str) -> Judge:
        for judge in self.judges:
            if judge.id == judge_id:
                return judge
        raise KeyError(judge_id)


def resolved_params(project: Project, owner: Judge | Candidate) -> dict:
    """The parameters of a judge or a candidate: the defaults, then its own."""
    return {**project.params, **owner.params}


# --- parameters -------------------------------------------------------------


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value) -> bool:
    return _is_int(value) or isinstance(value, float)


def _is_bool(value) -> bool:
    return isinstance(value, bool)


def _param_rule(setting: Setting):
    kind = "an integer" if setting.type == "int" else "a number"
    if setting.type == "bool":
        return _is_bool, "a boolean"
    check_type = _is_int if setting.type == "int" else _is_number
    low, high = setting.bounds or (None, None)
    if low is not None and high is not None:
        return (
            lambda v, f=check_type, lo=low, hi=high: f(v) and lo <= v <= hi
        ), f"{kind} from {low} to {high}"
    if low is not None:
        return (
            lambda v, f=check_type, lo=low: f(v) and v >= lo
        ), f"{kind}, {low} or more"
    return check_type, kind


# Neutral names: every provider maps them to its own (`num_predict` for Ollama).
# Anything engine-specific goes into `backend_options` of a candidate.
_PARAMS = {key: _param_rule(spec) for key, spec in param_specs().items()}


def clean_params(values, line) -> dict:
    """Checks generation parameters; `x-` names are dropped."""
    if not isinstance(values, dict):
        raise ProjectError("'params' must be an object.", line)
    clean = {}
    for name, value in values.items():
        if name.startswith(X_PREFIX):
            continue
        rule = _PARAMS.get(name)
        if rule is None:
            raise ProjectError(f"unknown parameter '{name}'.", line)
        check, what = rule
        if not check(value):
            raise ProjectError(f"parameter '{name}' must be {what}.", line)
        clean[name] = value
    return clean


# --- parsing ----------------------------------------------------------------

# record type -> (required fields, optional fields)
_SHAPES = {
    "lmao": ({"format"}, {"title"}),
    "provider": ({"id", "kind"}, {"base_url", "auth"}),
    "params": (set(), set(_PARAMS)),
    "judge": ({"provider", "model"}, {"id", "params"}),
    "candidate": (
        {"id", "provider", "model"},
        {"label", "params", "backend_options"},
    ),
    "judging": (set(), {"reference", "summary"}),
    "human": ({"percent"}, {"mode"}),
    "criteria": ({"text"}, set()),
    "scoring": (set(), set(thresholds())),
    "question": ({"id", "question"}, {"tag", "specific_rationale", "reference"}),
    "execution": (set(), {"workers", "timeout_s", "retries"}),
}
EXECUTION_FIELDS = _SHAPES["execution"][1]
# At most one of these per file.
_SINGLE = ("params", "judging", "human", "criteria", "scoring", "execution")


def _no_duplicates(pairs):
    record = {}
    for key, value in pairs:
        if key in record:
            raise ValueError(f"duplicate key '{key}'")
        record[key] = value
    return record


def _no_constant(name):
    raise ValueError(f"{name} is not allowed")


def _read_lines(text) -> list[tuple[int, dict]]:
    if not isinstance(text, str):
        raise ProjectError("the file must be text.")
    entries = []
    for number, raw in enumerate(text.removeprefix("\ufeff").split("\n"), 1):
        raw = raw.strip()
        if not raw:
            continue
        try:
            record = json.loads(
                raw, object_pairs_hook=_no_duplicates, parse_constant=_no_constant
            )
        except json.JSONDecodeError as e:
            raise ProjectError(
                f"invalid JSON: {e.msg} at column {e.colno}.", number
            ) from None
        except (ValueError, RecursionError) as e:
            raise ProjectError(f"invalid JSON: {e}.", number) from None
        if not isinstance(record, dict) or not isinstance(record.get("type"), str):
            raise ProjectError(
                "every line must be a JSON object with a 'type'.", number
            )
        entries.append((number, record))
    return entries


def _check_keys(record: dict, kind: str, line) -> None:
    required, optional = _SHAPES[kind]
    keys = {k for k in record if k != "type" and not k.startswith(X_PREFIX)}
    unknown = sorted(keys - required - optional)
    if unknown:
        raise ProjectError(f"unknown field '{unknown[0]}' in a {kind} record.", line)
    missing = sorted(required - keys)
    if missing:
        raise ProjectError(f"{kind} record needs '{missing[0]}'.", line)


def check_text(value, name, line, *, blank=False, limit=MAX_TEXT_CHARS) -> str:
    """Checks a string and returns it stripped."""
    if not isinstance(value, str):
        raise ProjectError(f"'{name}' must be a string.", line)
    value = value.strip()
    if not value and not blank:
        raise ProjectError(f"'{name}' must not be empty.", line)
    if len(value) > limit:
        raise ProjectError(f"'{name}' is too long (max {limit}).", line)
    return value


def check_id(value, name, line) -> str:
    """Checks the form of an id."""
    if not isinstance(value, str) or not _ID_RE.fullmatch(value):
        raise ProjectError(
            f"'{name}' must be an id: lowercase letters, digits, '.', '_' or '-', "
            "up to 64 characters.",
            line,
        )
    return value


def _base_url(value, line) -> str | None:
    if value is None:
        return None
    try:
        return normalize_url(value)
    except InvalidField as e:
        raise ProjectError(str(e), line) from None


def _auth(value, line) -> str | None:
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {"env"}:
        raise ProjectError("'auth' must be an object with one field, 'env'.", line)
    env = value["env"]
    if not isinstance(env, str) or not _ENV_RE.fullmatch(env):
        raise ProjectError(
            f"'auth' env must be a name that starts with {SECRET_PREFIX} "
            "(capital letters, digits and '_').",
            line,
        )
    return env


def _backend_options(value, line) -> dict:
    if value is None:
        return {}
    ok = isinstance(value, dict) and all(
        isinstance(name, str) and _ID_RE.fullmatch(name) and isinstance(options, dict)
        for name, options in value.items()
    )
    if not ok:
        raise ProjectError(
            "'backend_options' must map an engine name to an object of options.", line
        )
    return value


def _provider(record: dict, line) -> Provider:
    kind = record["kind"]
    if kind not in PROVIDER_KINDS:
        raise ProjectError(
            f"unknown provider kind {kind!r}. Use one of: {', '.join(PROVIDER_KINDS)}.",
            line,
        )
    base_url = _base_url(record.get("base_url"), line)
    if kind == "openai_compat" and base_url is None:
        raise ProjectError(f"an {kind} provider needs 'base_url'.", line)
    return Provider(
        id=check_id(record["id"], "id", line),
        kind=kind,
        base_url=base_url,
        auth_env=_auth(record.get("auth"), line),
    )


def _judge(record: dict, line) -> Judge:
    return Judge(
        id=check_id(record["id"], "id", line) if "id" in record else "judge",
        provider=check_id(record["provider"], "provider", line),
        model=check_text(record["model"], "model", line, limit=MAX_NAME_CHARS),
        params=clean_params(record.get("params", {}), line),
    )


def _judging(record: dict, line) -> dict:
    return {
        role: check_id(record[role], role, line)
        for role in ("reference", "summary")
        if role in record
    }


def parse_human(record: dict, line: int | None = None) -> HumanReview:
    """The human control sample of a `human` record or a payload."""
    percent = record.get("percent")
    if isinstance(percent, bool) or not isinstance(percent, int | float):
        raise ProjectError("'percent' must be a number.", line)
    if not 0 < percent <= 100:
        raise ProjectError("'percent' must be above 0 and at most 100.", line)
    mode = record.get("mode", HUMAN_OVERRIDE)
    if mode not in HUMAN_MODES:
        raise ProjectError(f"'mode' must be one of {', '.join(HUMAN_MODES)}.", line)
    return HumanReview(percent, mode)


def _candidate(record: dict, line) -> Candidate:
    model = check_text(record["model"], "model", line, limit=MAX_NAME_CHARS)
    label = model
    if "label" in record:
        label = check_text(record["label"], "label", line, limit=MAX_NAME_CHARS)
    return Candidate(
        id=check_id(record["id"], "id", line),
        provider=check_id(record["provider"], "provider", line),
        model=model,
        label=label,
        params=clean_params(record.get("params", {}), line),
        backend_options=_backend_options(record.get("backend_options"), line),
    )


def _question(record: dict, line) -> Question:
    reference = record.get("reference")
    if reference is not None:
        reference = check_text(reference, "reference", line, blank=True) or None
    return Question(
        id=check_id(record["id"], "id", line),
        question=check_text(record["question"], "question", line),
        tag=check_text(
            record.get("tag", ""), "tag", line, blank=True, limit=MAX_NAME_CHARS
        ),
        specific_rationale=check_text(
            record.get("specific_rationale", ""), "specific_rationale", line, blank=True
        ),
        reference=reference,
    )


def _defaults(record: dict, line) -> dict:
    return clean_params({k: v for k, v in record.items() if k != "type"}, line)


def _criteria(record: dict, line) -> str:
    return check_text(record["text"], "text", line)


def parse_scoring(record: dict, line) -> Scoring:
    """Reads a scoring record; a missing field takes its default."""
    given = {
        k: v for k, v in record.items() if k != "type" and k in _SHAPES["scoring"][1]
    }
    values = {**thresholds(), **given}
    high, low = values["pass_min_score"], values["critical_below"]
    rate, minimum = values["pass_rate"], values["min_questions"]
    if not (_is_int(high) and 0 <= high <= 100):
        raise ProjectError("'pass_min_score' must be an integer from 0 to 100.", line)
    if not (_is_int(low) and 0 <= low <= high):
        raise ProjectError(
            "'critical_below' must be an integer from 0 to 'pass_min_score'.", line
        )
    if not (_is_number(rate) and 0 <= rate <= 1):
        raise ProjectError("'pass_rate' must be a number from 0 to 1.", line)
    if not (_is_int(minimum) and minimum >= 1):
        raise ProjectError("'min_questions' must be an integer, 1 or more.", line)
    return Scoring(high, low, float(rate), minimum)


def parse_execution(record: dict, line) -> Execution:
    """Reads an execution record; a missing field stays None."""

    def number(key):
        value = record.get(key)
        if value is None:
            return None
        low, high = get_setting(SCOPE_EXECUTION, key).bounds
        if not (_is_int(value) and low <= value <= high):
            raise ProjectError(
                f"'{key}' must be an integer from {low} to {high}.", line
            )
        return value

    return Execution(
        workers=number("workers"),
        timeout_s=number("timeout_s"),
        retries=number("retries"),
    )


def has_results(text: str) -> bool:
    """Whether a file holds result records, which `parse_project` skips."""
    return any(record["type"] in RESULT_TYPES for _, record in _read_lines(text))


def _parse_partial_with_lines(
    text: str,
) -> tuple[PartialProject, list[tuple[int, str]]]:
    """Reads and validates any project file, including partial snippets.

    The header (`{"type": "lmao", "format": 2}`) is required; all other
    sections are optional. Result records (`RESULT_TYPES`) are skipped.

    Raises:
        ProjectError: On the first problem, with the line it is on.
    """
    entries = _read_lines(text)
    if not entries:
        raise ProjectError("the file is empty.")

    line, head = entries[0]
    if head["type"] != "lmao":
        raise ProjectError(
            f'the first record must be the header {{"type": "lmao", "format": {FORMAT}}}.',
            line,
        )
    _check_keys(head, "lmao", line)
    if not _is_int(head["format"]) or head["format"] != FORMAT:
        raise ProjectError(
            f"unsupported format {head['format']!r}: expected {FORMAT}.", line
        )
    title = check_text(
        head.get("title", ""), "title", line, blank=True, limit=MAX_NAME_CHARS
    )

    providers: dict[str, Provider] = {}
    candidates: dict[str, tuple[int, Candidate]] = {}
    questions: dict[str, tuple[int, Question]] = {}
    judges: dict[str, tuple[int, Judge]] = {}
    single: dict[str, tuple[int, dict]] = {}
    labels: set[str] = set()

    for line, record in entries[1:]:
        kind = record["type"]
        if kind in RESULT_TYPES:
            continue
        if kind == "lmao":
            raise ProjectError("the header can only be the first record.", line)
        if kind not in _SHAPES:
            raise ProjectError(f"unknown record type {kind!r}.", line)
        _check_keys(record, kind, line)

        if kind in _SINGLE:
            if kind in single:
                raise ProjectError(f"duplicate '{kind}' record.", line)
            single[kind] = (line, record)
        elif kind == "provider":
            provider = _provider(record, line)
            if provider.id in providers:
                raise ProjectError(f"duplicate provider id '{provider.id}'.", line)
            providers[provider.id] = provider
        elif kind == "judge":
            judge = _judge(record, line)
            if judge.id == "human":
                # It would take the column of the human score in a CSV export.
                raise ProjectError("the judge id 'human' is reserved.", line)
            if judge.id in judges:
                raise ProjectError(f"duplicate judge id '{judge.id}'.", line)
            judges[judge.id] = (line, judge)
        elif kind == "candidate":
            candidate = _candidate(record, line)
            if candidate.id in candidates:
                raise ProjectError(f"duplicate candidate id '{candidate.id}'.", line)
            if candidate.label in labels:
                raise ProjectError(
                    f"duplicate candidate label '{candidate.label}': "
                    "give each candidate its own 'label'.",
                    line,
                )
            labels.add(candidate.label)
            candidates[candidate.id] = (line, candidate)
        else:
            question = _question(record, line)
            if question.id in questions:
                raise ProjectError(f"duplicate question id '{question.id}'.", line)
            questions[question.id] = (line, question)

    if len(candidates) > MAX_CANDIDATES:
        raise ProjectError(f"too many candidates (max {MAX_CANDIDATES}).")
    if len(questions) > MAX_QUESTIONS:
        raise ProjectError(f"too many questions (max {MAX_QUESTIONS}).")

    def one(kind, build):
        if kind not in single:
            return None
        owner_line, record = single[kind]
        return build(record, owner_line)

    if len(judges) > MAX_JUDGES:
        raise ProjectError(f"too many judges (max {MAX_JUDGES}).")
    owner_refs = [(owner_line, j.provider) for owner_line, j in judges.values()]
    owner_refs.extend((owner_line, c.provider) for owner_line, c in candidates.values())
    judging = one("judging", _judging) or {}
    for role in judging.values():
        if role not in judges:
            raise ProjectError(f"unknown judge '{role}'.", single["judging"][0])

    return (
        PartialProject(
            title=title,
            providers=tuple(providers.values()),
            params=one("params", _defaults) or {},
            judges=tuple(j for _, j in judges.values()),
            candidates=tuple(c for _, c in candidates.values()),
            criteria=one("criteria", _criteria),
            scoring=one("scoring", parse_scoring),
            questions=tuple(q for _, q in questions.values()),
            execution=one("execution", parse_execution),
            reference_judge=judging.get("reference"),
            summary_judge=judging.get("summary"),
            human=one("human", parse_human),
        ),
        owner_refs,
    )


def parse_project_partial(text: str) -> PartialProject:
    """Reads and validates any project file, including partial snippets.

    The header (`{"type": "lmao", "format": 2}`) is required; all other
    sections are optional. Result records (`RESULT_TYPES`) are skipped.

    Raises:
        ProjectError: On the first problem, with the line it is on.
    """
    partial, _ = _parse_partial_with_lines(text)
    return partial


def parse_project(text: str) -> Project:
    """Reads and validates a complete, runnable project file.

    Args:
        text (str): The content of the file.

    Returns:
        Project: The project. Optional parts take their defaults.

    Raises:
        ProjectError: On the first problem, with the line it is on.
    """
    partial, owner_refs = _parse_partial_with_lines(text)
    if not partial.candidates:
        raise ProjectError("the file has no candidate record.")
    if not partial.questions:
        raise ProjectError("the file has no question record.")

    provider_ids = {p.id for p in partial.providers}
    for owner_line, provider_id in owner_refs:
        if provider_id not in provider_ids:
            raise ProjectError(f"unknown provider '{provider_id}'.", owner_line)

    return Project(
        title=partial.title,
        providers=partial.providers,
        params=partial.params,
        judges=partial.judges,
        candidates=partial.candidates,
        criteria=partial.criteria or "",
        scoring=partial.scoring or Scoring.default(),
        questions=partial.questions,
        execution=partial.execution or Execution(),
        reference_judge=partial.reference_judge,
        summary_judge=partial.summary_judge,
        human=partial.human,
    )


# --- writing ----------------------------------------------------------------


def to_records(project: Project) -> list[dict]:
    """The records of a project, header first. Defaults that were not set are
    left out, so `parse_project(to_text(project)) == project`."""
    header = {"type": "lmao", "format": FORMAT}
    if project.title:
        header["title"] = project.title
    records = [header]

    for provider in project.providers:
        record = {"type": "provider", "id": provider.id, "kind": provider.kind}
        if provider.base_url:
            record["base_url"] = provider.base_url
        if provider.auth_env:
            record["auth"] = {"env": provider.auth_env}
        records.append(record)

    if project.params:
        records.append({"type": "params", **project.params})

    for judge in project.judges:
        record = {"type": "judge", "id": judge.id, "provider": judge.provider}
        record["model"] = judge.model
        if judge.params:
            record["params"] = judge.params
        records.append(record)

    roles = {"reference": project.reference_judge, "summary": project.summary_judge}
    if any(roles.values()):
        records.append({"type": "judging", **{k: v for k, v in roles.items() if v}})

    if project.human is not None:
        records.append(
            {
                "type": "human",
                "percent": project.human.percent,
                "mode": project.human.mode,
            }
        )

    for candidate in project.candidates:
        record = {
            "type": "candidate",
            "id": candidate.id,
            "provider": candidate.provider,
            "model": candidate.model,
        }
        if candidate.label != candidate.model:
            record["label"] = candidate.label
        if candidate.params:
            record["params"] = candidate.params
        if candidate.backend_options:
            record["backend_options"] = candidate.backend_options
        records.append(record)

    if project.criteria:
        records.append({"type": "criteria", "text": project.criteria})
    records.append({"type": "scoring", **project.scoring.as_dict()})

    for question in project.questions:
        record = {"type": "question", "id": question.id}
        if question.tag:
            record["tag"] = question.tag
        record["question"] = question.question
        if question.specific_rationale:
            record["specific_rationale"] = question.specific_rationale
        if question.reference is not None:
            record["reference"] = question.reference
        records.append(record)

    execution = {k: v for k, v in asdict(project.execution).items() if v is not None}
    if execution:
        records.append({"type": "execution", **execution})
    return records


def to_text(project: Project) -> str:
    """The project as the text of a file: one record per line."""
    return "".join(
        json.dumps(record, ensure_ascii=False) + "\n" for record in to_records(project)
    )


def portable(project: Project) -> Project:
    """The project without the addresses that mean nothing on another machine.

    A provider that can be connected only once (Ollama, llama.cpp) is known by
    its kind: where it listens is a fact of the machine, so it is left out. The
    address of any other provider is part of what it is and stays.
    """
    providers = tuple(
        replace(provider, base_url=None)
        if PROVIDER_KINDS[provider.kind].single
        else provider
        for provider in project.providers
    )
    return replace(project, providers=providers)


# --- hashes -----------------------------------------------------------------


def _normalize(value):
    """0 and 0.0 are the same parameter."""
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, dict):
        return {key: _normalize(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalize(item) for item in value]
    return value


def _digest(value) -> str:
    """SHA-256 of the canonical JSON of a value: sorted keys, no spaces, UTF-8."""
    canonical = json.dumps(
        _normalize(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _answer_template() -> str:
    return build_answer_prompt("{question}")


def _grading_templates() -> list:
    return [
        GRADER_SYSTEM,
        REFERENCE_SYSTEM,
        GRADE_SCHEMA,
        _answer_template(),
        build_grading_prompt(
            "{question}", "{reference}", "{general}", "{specific}", "{answer}"
        ),
    ]


def _judge_identity(project: Project, judge: Judge) -> dict:
    return {
        "kind": project.provider(judge.provider).kind,
        "model": judge.model,
        "params": resolved_params(project, judge),
    }


def _candidate_identity(project: Project, candidate: Candidate) -> dict:
    """What makes a candidate that candidate: the engine kind, never its URL."""
    return {
        "kind": project.provider(candidate.provider).kind,
        "model": candidate.model,
        "params": resolved_params(project, candidate),
        "backend_options": candidate.backend_options,
    }


def answer_input_sha256(
    project: Project, candidate: Candidate, question: Question
) -> str:
    """The identity of one answer task: what is asked, of what, with which
    parameters and prompt. Ids and names are not in it, so adding a candidate
    never repeats the work of the others."""
    return _digest(
        {
            "template": _answer_template(),
            "candidate": _candidate_identity(project, candidate),
            "question": question.question,
        }
    )


def grading_profile_sha256(project: Project, judge: Judge) -> str:
    """The identity of how one judge grades: the judge, its parameters, the
    general criteria and the prompts. A question's own criteria and reference
    belong to the grading task, not to the profile."""
    return _digest(
        {
            "judge": _judge_identity(project, judge),
            "criteria": project.criteria,
            "templates": _grading_templates(),
        }
    )


def layer_hashes(project: Project) -> dict[str, str]:
    """Three hashes with different reach.

    - answers: what a candidate is asked. A change invalidates answers (and so
      grades).
    - grading: the judge, criteria, prompts, references. A change invalidates
      grades only.
    - scoring: how results are counted. A change invalidates only the analysis.

    Order does not matter. Titles, tags, labels, provider ids, URLs, keys and
    execution settings are not in any of them.
    """
    answers = {
        "template": _answer_template(),
        "candidates": {
            c.id: _candidate_identity(project, c) for c in project.candidates
        },
        "questions": {q.id: q.question for q in project.questions},
    }
    grading = {
        "profiles": sorted(grading_profile_sha256(project, j) for j in project.judges),
        "generate_references": project.reference_judge is not None,
        "questions": {
            q.id: [q.question, q.specific_rationale, q.reference]
            for q in project.questions
        },
    }
    return {
        "answers": _digest(answers),
        "grading": _digest(grading),
        "scoring": _digest(
            {
                **project.scoring.as_dict(),
                "summary": project.summary_judge is not None,
                "human": project.human and [project.human.percent, project.human.mode],
            }
        ),
    }


def definition_sha256(project: Project) -> str:
    """One hash of the whole definition. Two machines with the same value are
    running the same project, whatever their URLs and worker counts."""
    return _digest(layer_hashes(project))
