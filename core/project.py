"""The project file: the definition of a whole run, as typed JSONL.

One JSON object per line. Line 1 is the header {"type": "lmao", "format": 1};
every other line is a record that maps to one section of the setup form:
`provider`, `judge`, `candidate` (one per model), `criteria`, `question` (one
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
import re
from collections.abc import Mapping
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
from .scoring import thresholds
from .settings import (
    SCOPE_CANDIDATE,
    SCOPE_EXECUTION,
    SCOPE_JUDGE,
    Setting,
    get_setting,
    param_specs,
    scope_defaults,
)

FORMAT = 1
X_PREFIX = "x-"
# A spec may only name variables with this prefix, so it cannot read the
# environment in general (AWS keys, tokens of other tools).
SECRET_PREFIX = "LMAO_SECRET_"

MAX_QUESTIONS = 10_000
MAX_CANDIDATES = 1_000
MAX_TEXT_CHARS = 200_000
MAX_NAME_CHARS = 200
# The largest file the setup import takes.
MAX_PROJECT_CHARS = 2_000_000
MAX_PROJECT_BYTES = 2 * 1024 * 1024  # PROJECT_MAX_BYTES in frontend/project.ts
# Records of an export that are not part of the definition.
RESULT_TYPES = frozenset({"run", "answer", "grade", "summary"})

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
class PartialProject:
    """A validated subset of a project file. Any section may be omitted."""

    title: str
    providers: tuple[Provider, ...]
    params: dict
    judge: Judge | None
    candidates: tuple[Candidate, ...]
    criteria: str | None
    scoring: Scoring | None
    questions: tuple[Question, ...]
    execution: Execution | None

    @property
    def has_content(self) -> bool:
        return bool(
            self.providers
            or self.params
            or self.judge is not None
            or self.candidates
            or self.criteria is not None
            or self.scoring is not None
            or self.questions
            or self.execution is not None
        )

    @property
    def is_complete(self) -> bool:
        return self.judge is not None and bool(self.candidates) and bool(self.questions)


@dataclass(frozen=True)
class Project:
    """A whole run, as it was defined.

    Attributes:
        params (dict): Defaults for every call; a judge or a candidate overrides
            them with its own `params`.
    """

    title: str
    providers: tuple[Provider, ...]
    params: dict
    judge: Judge
    candidates: tuple[Candidate, ...]
    criteria: str
    scoring: Scoring
    questions: tuple[Question, ...]
    execution: Execution

    def provider(self, provider_id: str) -> Provider:
        for provider in self.providers:
            if provider.id == provider_id:
                return provider
        raise KeyError(provider_id)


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


def _clean_params(values, line) -> dict:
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
    "criteria": ({"text"}, set()),
    "scoring": (set(), set(thresholds())),
    "question": ({"id", "question"}, {"tag", "specific_rationale", "reference"}),
    "execution": (set(), {"workers", "timeout_s", "retries"}),
}
# At most one of these per file.
_SINGLE = ("params", "judge", "criteria", "scoring", "execution")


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


def _text(value, name, line, *, blank=False, limit=MAX_TEXT_CHARS) -> str:
    if not isinstance(value, str):
        raise ProjectError(f"'{name}' must be a string.", line)
    value = value.strip()
    if not value and not blank:
        raise ProjectError(f"'{name}' must not be empty.", line)
    if len(value) > limit:
        raise ProjectError(f"'{name}' is too long (max {limit}).", line)
    return value


def _ident(value, name, line) -> str:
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
        id=_ident(record["id"], "id", line),
        kind=kind,
        base_url=base_url,
        auth_env=_auth(record.get("auth"), line),
    )


def _judge(record: dict, line) -> Judge:
    return Judge(
        id=_ident(record["id"], "id", line) if "id" in record else "judge",
        provider=_ident(record["provider"], "provider", line),
        model=_text(record["model"], "model", line, limit=MAX_NAME_CHARS),
        params=_clean_params(record.get("params", {}), line),
    )


def _candidate(record: dict, line) -> Candidate:
    model = _text(record["model"], "model", line, limit=MAX_NAME_CHARS)
    label = model
    if "label" in record:
        label = _text(record["label"], "label", line, limit=MAX_NAME_CHARS)
    return Candidate(
        id=_ident(record["id"], "id", line),
        provider=_ident(record["provider"], "provider", line),
        model=model,
        label=label,
        params=_clean_params(record.get("params", {}), line),
        backend_options=_backend_options(record.get("backend_options"), line),
    )


def _question(record: dict, line) -> Question:
    reference = record.get("reference")
    if reference is not None:
        reference = _text(reference, "reference", line, blank=True) or None
    return Question(
        id=_ident(record["id"], "id", line),
        question=_text(record["question"], "question", line),
        tag=_text(record.get("tag", ""), "tag", line, blank=True, limit=MAX_NAME_CHARS),
        specific_rationale=_text(
            record.get("specific_rationale", ""), "specific_rationale", line, blank=True
        ),
        reference=reference,
    )


def _defaults(record: dict, line) -> dict:
    return _clean_params({k: v for k, v in record.items() if k != "type"}, line)


def _criteria(record: dict, line) -> str:
    return _text(record["text"], "text", line)


def _scoring(record: dict, line) -> Scoring:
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


def _execution(record: dict, line) -> Execution:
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

    The header (`{"type": "lmao", "format": 1}`) is required; all other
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
    title = _text(
        head.get("title", ""), "title", line, blank=True, limit=MAX_NAME_CHARS
    )

    providers: dict[str, Provider] = {}
    candidates: dict[str, tuple[int, Candidate]] = {}
    questions: dict[str, tuple[int, Question]] = {}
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

    judge = one("judge", _judge)
    owner_refs: list[tuple[int, str]] = []
    if judge is not None:
        owner_refs.append((single["judge"][0], judge.provider))
    owner_refs.extend((owner_line, c.provider) for owner_line, c in candidates.values())

    return (
        PartialProject(
            title=title,
            providers=tuple(providers.values()),
            params=one("params", _defaults) or {},
            judge=judge,
            candidates=tuple(c for _, c in candidates.values()),
            criteria=one("criteria", _criteria),
            scoring=one("scoring", _scoring),
            questions=tuple(q for _, q in questions.values()),
            execution=one("execution", _execution),
        ),
        owner_refs,
    )


def parse_project_partial(text: str) -> PartialProject:
    """Reads and validates any project file, including partial snippets.

    The header (`{"type": "lmao", "format": 1}`) is required; all other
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
    if partial.judge is None:
        raise ProjectError("the file has no judge record.")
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
        judge=partial.judge,
        candidates=partial.candidates,
        criteria=partial.criteria or "",
        scoring=partial.scoring or Scoring.default(),
        questions=partial.questions,
        execution=partial.execution or Execution(),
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

    judge = project.judge
    record = {"type": "judge", "id": judge.id, "provider": judge.provider}
    record["model"] = judge.model
    if judge.params:
        record["params"] = judge.params
    records.append(record)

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


def _judge_identity(project: Project) -> dict:
    judge = project.judge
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


def grading_profile_sha256(project: Project) -> str:
    """The identity of how answers are graded: the judge, its parameters, the
    general criteria and the prompts. A question's own criteria and reference
    belong to the grading task, not to the profile."""
    return _digest(
        {
            "judge": _judge_identity(project),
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
        "profile": grading_profile_sha256(project),
        "questions": {
            q.id: [q.question, q.specific_rationale, q.reference]
            for q in project.questions
        },
    }
    return {
        "answers": _digest(answers),
        "grading": _digest(grading),
        "scoring": _digest(project.scoring.as_dict()),
    }


def definition_sha256(project: Project) -> str:
    """One hash of the whole definition. Two machines with the same value are
    running the same project, whatever their URLs and worker counts."""
    return _digest(layer_hashes(project))


# --- from the web UI --------------------------------------------------------

# How a provider of a project file stands against the connected ones.
ISSUE_BOUND = "bound"
ISSUE_CONFLICT = "conflict"
ISSUE_MISSING = "missing"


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


def _object(payload: dict, key: str) -> dict:
    value = payload.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ProjectError(f"'{key}' must be an object.")
    return value


def candidate_params_of(payload: dict) -> dict:
    """The parameters of the candidates of a payload: the registry defaults,
    then the values the form changed."""
    return {
        **scope_defaults(SCOPE_CANDIDATE),
        **_clean_params(_object(payload, "candidate_params"), None),
    }


def judge_params_of(payload: dict) -> dict:
    """The parameters of the judge of a payload, like `candidate_params_of`."""
    return {
        **scope_defaults(SCOPE_JUDGE),
        **_clean_params(_object(payload, "judge_params"), None),
    }


def _scoring_of(payload: dict) -> Scoring:
    given = _object(payload, "scoring")
    unknown = sorted(set(given) - set(thresholds()))
    if unknown:
        raise ProjectError(f"unknown scoring field '{unknown[0]}'.")
    return _scoring({"type": "scoring", **given}, None)


def _execution_of(payload: dict, base: Execution | None) -> Execution:
    """The execution limits of a run: what the form gave, else the server's."""
    given = _object(payload, "execution")
    unknown = sorted(set(given) - set(_SHAPES["execution"][1]))
    if unknown:
        raise ProjectError(f"unknown execution field '{unknown[0]}'.")
    own = _execution({"type": "execution", **given}, None)
    base = base or Execution()
    return Execution(
        workers=own.workers if own.workers is not None else base.workers,
        timeout_s=own.timeout_s if own.timeout_s is not None else base.timeout_s,
        retries=own.retries if own.retries is not None else base.retries,
    )


def _question_ids(cases: list) -> list[str]:
    """The id of every question: the one the case brings, else the first free
    q<N>, counting from the position of the case."""
    given: list[str | None] = []
    for case in cases:
        raw = case.get("id")
        given.append(
            _ident(raw.strip(), "id", None)
            if isinstance(raw, str) and raw.strip()
            else None
        )

    taken: set[str] = set()
    for question_id in given:
        if question_id is None:
            continue
        if question_id in taken:
            raise ProjectError(f"duplicate question id '{question_id}'.")
        taken.add(question_id)

    ids = []
    for index, question_id in enumerate(given, 1):
        if question_id is None:
            number = index
            while f"q{number}" in taken:
                number += 1
            question_id = f"q{number}"
            taken.add(question_id)
        ids.append(question_id)
    return ids


_ENTRY_FIELDS = frozenset({"id", "model", "label", "provider", "params"})


def _free_name(base: str, taken: set[str], suffix: str = " #{}") -> str:
    """`base`, or the first numbered form of it that is not taken."""
    name, number = base, 1
    while name in taken:
        number += 1
        tail = suffix.format(number)
        name = base[: MAX_NAME_CHARS - len(tail)] + tail
    return name


def _given(entries: list[dict], key: str, check) -> list[str | None]:
    """The explicit values of `key`, checked and unique; None where omitted."""
    values: list[str | None] = []
    seen: set[str] = set()
    for entry in entries:
        value = check(entry[key], key, None) if entry.get(key) else None
        if value in seen:
            raise ProjectError(f"duplicate candidate {key} '{value}'.")
        if value is not None:
            seen.add(value)
        values.append(value)
    return values


def _name(value, name, line) -> str:
    return _text(value, name, line, limit=MAX_NAME_CHARS)


def _candidates_of(
    payload: dict, providers: Mapping[str, Provider]
) -> tuple[Candidate, ...]:
    """The candidates of a payload, given as model names or as entries.

    Names are deduplicated; entries are not, so one model can be measured with
    several sets of parameters. Each candidate gets the registry defaults, then
    `candidate_params`, then its own `params`.
    """
    raw = payload["candidates"]
    if all(isinstance(item, str) for item in raw):
        entries = [{"model": m} for m in dict.fromkeys(n.strip() for n in raw)]
    else:
        entries = raw
    if len(entries) > MAX_CANDIDATES:
        raise ProjectError(f"too many candidates (max {MAX_CANDIDATES}).")

    for entry in entries:
        unknown = sorted(set(entry) - _ENTRY_FIELDS)
        if unknown:
            raise ProjectError(f"unknown candidate field '{unknown[0]}'.")

    ids = _given(entries, "id", _ident)
    labels = _given(entries, "label", _name)
    # Explicit values are reserved first, so a generated one cannot take them.
    taken_ids = {value for value in ids if value}
    taken_labels = {value for value in labels if value}

    base = candidate_params_of(payload)
    candidates = []
    number = 1
    for entry, candidate_id, label in zip(entries, ids, labels):
        model = _name(entry.get("model"), "model", None)
        provider = entry.get("provider") or payload.get("candidate_provider")
        if provider not in providers:
            raise ProjectError(f"unknown provider '{provider}'.")
        if candidate_id is None:
            while f"c{number}" in taken_ids:
                number += 1
            candidate_id = f"c{number}"
            taken_ids.add(candidate_id)
        if label is None:
            # Results are shown and counted by label, so it must be unique.
            label = _free_name(model, taken_labels)
            taken_labels.add(label)
        candidates.append(
            Candidate(
                id=candidate_id,
                provider=provider,
                model=model,
                label=label,
                params={
                    **base,
                    **_clean_params(
                        {} if entry.get("params") is None else entry["params"], None
                    ),
                },
            )
        )
    return tuple(candidates)


def build_project(
    payload: dict,
    providers: Mapping[str, Provider],
    execution: Execution | None = None,
) -> Project:
    """Turns the validated payload of /api/evaluate into a project.

    The judge and every candidate name a provider by id. The generation
    parameters are written into the project: the registry defaults, then what the
    form changed (`candidate_params`, `judge_params`, and the `params` of a
    candidate), so a resumed run does not depend on what the code says later.
    `scoring` and `execution` work the same way.

    Args:
        payload (dict): judge_provider, judge, candidates (model names, or
            entries with model and optional id, label, provider and params),
            candidate_provider (the provider of candidates that name none),
            base_rationale, test_cases (each may bring an `id`) and the optional
            candidate_params, judge_params, scoring and execution.
        providers (Mapping): The connected providers by id, as project records.
        execution (Execution, optional): The server-level limits; the payload's
            own `execution` wins.

    Raises:
        ProjectError: If a provider is not connected or a parameter, an id or a
            label is not acceptable.
    """
    judge_provider = payload["judge_provider"]
    if judge_provider not in providers:
        raise ProjectError(f"unknown provider '{judge_provider}'.")
    candidates = _candidates_of(payload, providers)
    used = {
        provider_id: providers[provider_id]
        for provider_id in (*(c.provider for c in candidates), judge_provider)
    }

    cases = payload["test_cases"]
    questions = tuple(
        Question(
            id=question_id,
            question=case["question"].strip(),
            tag=(case.get("tag") or "").strip() or f"Q{index}",
            specific_rationale=(case.get("specific_rationale") or "").strip(),
            reference=(case.get("reference") or "").strip() or None,
        )
        for index, (question_id, case) in enumerate(zip(_question_ids(cases), cases), 1)
    )

    return Project(
        title="",
        providers=tuple(used.values()),
        params={},
        judge=Judge(
            id="judge",
            provider=judge_provider,
            model=payload["judge"].strip(),
            params=judge_params_of(payload),
        ),
        candidates=candidates,
        criteria=(payload.get("base_rationale") or "").strip(),
        scoring=_scoring_of(payload),
        questions=questions,
        execution=_execution_of(payload, execution),
    )


def _changed(values: dict, defaults: dict) -> dict:
    """The values that differ from the defaults: what the form shows as typed."""
    return {key: value for key, value in values.items() if defaults.get(key) != value}


def _issue(provider: Provider, known: Mapping[str, Provider]) -> str:
    """How a provider of a file stands against the connected ones. A file that
    names no address is bound to the address the registry has; one that names
    another address never gets the key of the registry."""
    connected = known.get(provider.id)
    if connected is None:
        return ISSUE_MISSING
    same_address = provider.base_url is None or provider.base_url == connected.base_url
    if connected.kind == provider.kind and same_address:
        return ISSUE_BOUND
    return ISSUE_CONFLICT


def _partial_resolved_params(partial: PartialProject, owner) -> dict:
    return {**partial.params, **owner.params}


def _partial_provider_issue(
    provider_id: str,
    providers_by_id: dict[str, Provider],
    known: Mapping[str, Provider],
) -> str:
    provider = providers_by_id.get(provider_id)
    if provider is not None:
        return _issue(provider, known)
    return ISSUE_BOUND if provider_id in known else ISSUE_MISSING


def _candidates_form(candidates: tuple[Candidate, ...], params: list[dict]) -> dict:
    """The candidate part of the setup form.

    `candidate_params` holds the changes that all candidates share, and every
    entry of `candidate_entries` only what it changes on top of them.
    `candidate_entries` can be sent back as `candidates` without loss;
    `candidates` and `candidate_provider` are the short form of older clients.

    Args:
        candidates (tuple): The candidates, at least one.
        params (list): The resolved parameters of each, in the same order.

    Raises:
        ProjectError: If a candidate has `backend_options`.
    """
    for candidate in candidates:
        if candidate.backend_options:
            raise ProjectError(
                f"candidate '{candidate.label}' has backend_options: "
                "the form cannot show them."
            )
    defaults = scope_defaults(SCOPE_CANDIDATE)
    changed = [_changed(values, defaults) for values in params]
    shared = {
        key: value
        for key, value in changed[0].items()
        if all(key in other and other[key] == value for other in changed[1:])
    }
    return {
        "candidate_provider": candidates[0].provider,
        "candidates": list(dict.fromkeys(c.model for c in candidates)),
        "candidate_entries": [
            {
                "id": candidate.id,
                "model": candidate.model,
                "label": candidate.label,
                "provider": candidate.provider,
                "params": _changed(own, shared),
            }
            for candidate, own in zip(candidates, changed)
        ],
        "candidate_params": shared,
    }


def partial_form_of(partial: PartialProject, known: Mapping[str, Provider]) -> dict:
    """Converts a `PartialProject` into a partial setup form payload.

    Only sections present in the file are populated and listed in `present`.
    """
    providers_by_id = {p.id: p for p in partial.providers}
    present: list[str] = []
    notes: list[str] = []
    issues: dict[str, str] = {}
    form: dict = {}

    if partial.judge is not None:
        present.append("judge")
        form["judge_provider"] = partial.judge.provider
        form["judge"] = partial.judge.model
        issues[partial.judge.provider] = _partial_provider_issue(
            partial.judge.provider, providers_by_id, known
        )
        form["judge_params"] = _changed(
            _partial_resolved_params(partial, partial.judge),
            scope_defaults(SCOPE_JUDGE),
        )
    elif partial.params:
        form["judge_params"] = _changed(partial.params, scope_defaults(SCOPE_JUDGE))

    if partial.candidates:
        present.append("candidates")
        form.update(
            _candidates_form(
                partial.candidates,
                [_partial_resolved_params(partial, c) for c in partial.candidates],
            )
        )
        for candidate in partial.candidates:
            issues[candidate.provider] = _partial_provider_issue(
                candidate.provider, providers_by_id, known
            )
    elif partial.params:
        form["candidate_params"] = _changed(
            partial.params, scope_defaults(SCOPE_CANDIDATE)
        )

    if partial.params:
        present.append("params")

    if partial.criteria is not None:
        present.append("criteria")
        form["base_rationale"] = partial.criteria

    if partial.questions:
        present.append("questions")
        form["test_cases"] = [
            {
                "id": question.id,
                "tag": "" if question.tag == f"Q{index}" else question.tag,
                "question": question.question,
                "specific_rationale": question.specific_rationale,
                "reference": question.reference or "",
            }
            for index, question in enumerate(partial.questions, 1)
        ]

    if partial.scoring is not None:
        present.append("scoring")
        form["scoring"] = _changed(partial.scoring.as_dict(), thresholds())

    if partial.execution is not None:
        execution = partial.execution
        if execution.workers is not None or execution.timeout_s is not None:
            notes.append(
                "workers and call timeout of the file are not used: "
                "they come from the settings screen"
            )
        present.append("execution")
        form["execution"] = (
            {"retries": execution.retries} if execution.retries is not None else {}
        )

    return {
        **form,
        "present": present,
        "complete": partial.is_complete,
        "provider_issues": issues,
        "notes": notes,
    }


def form_of(project: Project, known: Mapping[str, Provider]) -> dict:
    """The setup form of a project, in the shape of the /api/evaluate payload.

    The inverse of `build_project` for what the form can show: parameters that
    equal the default and default tags are left out, so the form reads as typed.
    Nothing is registered or contacted: the providers of the file are only
    compared with the connected ones.

    Args:
        project (Project): The project.
        known (Mapping): The connected providers by id, as project records.

    Returns:
        dict: judge_provider, judge, candidate_provider, candidates (model
            names), candidate_entries (see `_candidates_form`), base_rationale,
            test_cases (id, tag, question, specific_rationale, reference),
            candidate_params, judge_params, scoring, execution (retries only),
            provider_issues (provider id to `bound`, `conflict` or `missing`)
            and notes (what the form does not take over).

    Raises:
        ProjectError: If a candidate has `backend_options`.
    """
    notes: list[str] = []
    execution = project.execution
    if execution.workers is not None or execution.timeout_s is not None:
        notes.append(
            "workers and call timeout of the file are not used: "
            "they come from the settings screen"
        )

    issues = {
        provider.id: _issue(provider, known)
        for provider in (
            project.provider(project.judge.provider),
            *(project.provider(c.provider) for c in project.candidates),
        )
    }
    return {
        "judge_provider": project.judge.provider,
        "judge": project.judge.model,
        **_candidates_form(
            project.candidates,
            [resolved_params(project, c) for c in project.candidates],
        ),
        "base_rationale": project.criteria,
        "test_cases": [
            {
                "id": question.id,
                "tag": "" if question.tag == f"Q{index}" else question.tag,
                "question": question.question,
                "specific_rationale": question.specific_rationale,
                "reference": question.reference or "",
            }
            for index, question in enumerate(project.questions, 1)
        ],
        "judge_params": _changed(
            resolved_params(project, project.judge), scope_defaults(SCOPE_JUDGE)
        ),
        "scoring": _changed(project.scoring.as_dict(), thresholds()),
        "execution": (
            {"retries": execution.retries} if execution.retries is not None else {}
        ),
        "provider_issues": issues,
        "notes": notes,
    }
