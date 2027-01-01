"""The setup form of the web UI, to and from a project (`core.project`).

`build_project` turns the payload of /api/evaluate into a project. `form_of` and
`partial_form_of` turn a project file back into that payload.

Pure module: no I/O and no model calls.
"""

from collections.abc import Mapping

from .project import (
    EXECUTION_FIELDS,
    MAX_CANDIDATES,
    MAX_JUDGES,
    MAX_NAME_CHARS,
    Candidate,
    Execution,
    HumanReview,
    Judge,
    PartialProject,
    Project,
    ProjectError,
    Provider,
    Question,
    Scoring,
    check_id,
    check_text,
    clean_params,
    parse_execution,
    parse_human,
    parse_scoring,
    resolved_params,
)
from .scoring import thresholds
from .settings import SCOPE_CANDIDATE, SCOPE_JUDGE, scope_defaults

# How a provider of a project file stands against the connected ones.
ISSUE_BOUND = "bound"
ISSUE_CONFLICT = "conflict"
ISSUE_MISSING = "missing"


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
        **clean_params(_object(payload, "candidate_params"), None),
    }


def judges_of(payload: dict) -> tuple[Judge, ...]:
    """The judges of a payload. A single judge without an id is `judge`, one of
    several is `j<position>`.

    Raises:
        ProjectError: For too many judges, a bad or repeated id, a bad model
            name or a parameter that is not acceptable.
    """
    entries = payload.get("judges") or []
    if len(entries) > MAX_JUDGES:
        raise ProjectError(f"too many judges (max {MAX_JUDGES}).")
    judges: dict[str, Judge] = {}
    for position, entry in enumerate(entries, 1):
        given = entry.get("id") or ("judge" if len(entries) == 1 else f"j{position}")
        judge_id = check_id(given, "judge", None)
        if judge_id == "human":
            raise ProjectError("the judge id 'human' is reserved.")
        if judge_id in judges:
            raise ProjectError(f"duplicate judge id '{judge_id}'.")
        model = entry["model"].strip()
        if not model or len(model) > MAX_NAME_CHARS:
            raise ProjectError(
                f"the judge model must be 1 to {MAX_NAME_CHARS} characters."
            )
        judges[judge_id] = Judge(
            id=judge_id,
            provider=entry["provider"],
            model=model,
            params=judge_params_of(entry.get("params")),
        )
    return tuple(judges.values())


def role_of(payload: dict, key: str, judges: tuple[Judge, ...]) -> str | None:
    """The judge a role of the payload names. None turns the role off.

    Raises:
        ProjectError: If no judge has that id.
    """
    judge_id = payload.get(key)
    if judge_id is not None and judge_id not in {judge.id for judge in judges}:
        raise ProjectError(f"'{key}' names an unknown judge.")
    return judge_id


def _human_of(payload: dict) -> HumanReview | None:
    value = payload.get("human")
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ProjectError("'human' must be an object.")
    return parse_human(value)


def _human_form(human: HumanReview) -> dict:
    return {"percent": human.percent, "mode": human.mode}


def judge_params_of(params: dict | None) -> dict:
    """All parameters of a judge: the defaults, then the given ones."""
    return {
        **scope_defaults(SCOPE_JUDGE),
        **clean_params(params or {}, None),
    }


def _scoring_of(payload: dict) -> Scoring:
    given = _object(payload, "scoring")
    unknown = sorted(set(given) - set(thresholds()))
    if unknown:
        raise ProjectError(f"unknown scoring field '{unknown[0]}'.")
    return parse_scoring({"type": "scoring", **given}, None)


def _execution_of(payload: dict, base: Execution | None) -> Execution:
    """The execution limits of a run: what the form gave, else the server's."""
    given = _object(payload, "execution")
    unknown = sorted(set(given) - set(EXECUTION_FIELDS))
    if unknown:
        raise ProjectError(f"unknown execution field '{unknown[0]}'.")
    own = parse_execution({"type": "execution", **given}, None)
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
            check_id(raw.strip(), "id", None)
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
    return check_text(value, name, line, limit=MAX_NAME_CHARS)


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

    ids = _given(entries, "id", check_id)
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
                    **clean_params(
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
    form changed (`candidate_params`, the `params` of a judge, and the `params` of a
    candidate), so a resumed run does not depend on what the code says later.
    `scoring` and `execution` work the same way.

    Args:
        payload (dict): judges (id, provider, model, params), reference_judge
            and summary_judge (judge ids or null), candidates (model names, or
            entries with model and optional id, label, provider and params),
            candidate_provider (the provider of candidates that name none),
            base_rationale, test_cases (each may bring an `id`) and the optional
            candidate_params, scoring, execution and human.
        providers (Mapping): The connected providers by id, as project records.
        execution (Execution, optional): The server-level limits; the payload's
            own `execution` wins.

    Raises:
        ProjectError: If a provider is not connected or a parameter, an id or a
            label is not acceptable.
    """
    judges = judges_of(payload)
    for judge in judges:
        if judge.provider not in providers:
            raise ProjectError(f"unknown provider '{judge.provider}'.")
    candidates = _candidates_of(payload, providers)
    used = {
        provider_id: providers[provider_id]
        for provider_id in (
            *(c.provider for c in candidates),
            *(j.provider for j in judges),
        )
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
        judges=judges,
        candidates=candidates,
        criteria=(payload.get("base_rationale") or "").strip(),
        scoring=_scoring_of(payload),
        questions=questions,
        execution=_execution_of(payload, execution),
        reference_judge=role_of(payload, "reference_judge", judges),
        summary_judge=role_of(payload, "summary_judge", judges),
        human=_human_of(payload),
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


def _judges_form(judges: tuple[Judge, ...], params: list[dict]) -> list[dict]:
    """The judges as the payload takes them; `params` only what differs from the
    defaults."""
    defaults = scope_defaults(SCOPE_JUDGE)
    return [
        {
            "id": judge.id,
            "provider": judge.provider,
            "model": judge.model,
            "params": _changed(own, defaults),
        }
        for judge, own in zip(judges, params)
    ]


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


def _test_cases(questions: tuple[Question, ...]) -> list[dict]:
    """The questions as the form shows them; a default tag is left empty."""
    return [
        {
            "id": question.id,
            "tag": "" if question.tag == f"Q{index}" else question.tag,
            "question": question.question,
            "specific_rationale": question.specific_rationale,
            "reference": question.reference or "",
        }
        for index, question in enumerate(questions, 1)
    ]


def _execution_form(execution: Execution) -> tuple[dict, list[str]]:
    """The execution part of the form, and notes on what it does not take over."""
    notes = []
    if execution.workers is not None or execution.timeout_s is not None:
        notes.append(
            "workers and call timeout of the file are not used: "
            "they come from the settings screen"
        )
    form = {"retries": execution.retries} if execution.retries is not None else {}
    return form, notes


def partial_form_of(partial: PartialProject, known: Mapping[str, Provider]) -> dict:
    """Converts a `PartialProject` into a partial setup form payload.

    Only sections present in the file are populated and listed in `present`.
    """
    providers_by_id = {p.id: p for p in partial.providers}
    present: list[str] = []
    notes: list[str] = []
    issues: dict[str, str] = {}
    form: dict = {}

    if partial.judges:
        present.append("judge")
        form["judges"] = _judges_form(
            partial.judges,
            [_partial_resolved_params(partial, j) for j in partial.judges],
        )
        form["reference_judge"] = partial.reference_judge
        form["summary_judge"] = partial.summary_judge
        for judge in partial.judges:
            issues[judge.provider] = _partial_provider_issue(
                judge.provider, providers_by_id, known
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
        form["test_cases"] = _test_cases(partial.questions)

    if partial.scoring is not None:
        present.append("scoring")
        form["scoring"] = _changed(partial.scoring.as_dict(), thresholds())

    if partial.execution is not None:
        present.append("execution")
        form["execution"], notes = _execution_form(partial.execution)

    if partial.human:
        form["human"] = _human_form(partial.human)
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
        dict: judges, reference_judge, summary_judge, candidate_provider,
            candidates (model
            names), candidate_entries (see `_candidates_form`), base_rationale,
            test_cases (id, tag, question, specific_rationale, reference),
            candidate_params, scoring, execution (retries only),
            provider_issues (provider id to `bound`, `conflict` or `missing`)
            and notes (what the form does not take over).

    Raises:
        ProjectError: If a candidate has `backend_options`.
    """
    execution_form, notes = _execution_form(project.execution)
    issues = {
        provider.id: _issue(provider, known)
        for provider in (
            *(project.provider(j.provider) for j in project.judges),
            *(project.provider(c.provider) for c in project.candidates),
        )
    }
    return {
        "judges": _judges_form(
            project.judges, [resolved_params(project, j) for j in project.judges]
        ),
        "reference_judge": project.reference_judge,
        "summary_judge": project.summary_judge,
        **_candidates_form(
            project.candidates,
            [resolved_params(project, c) for c in project.candidates],
        ),
        "base_rationale": project.criteria,
        "test_cases": _test_cases(project.questions),
        "scoring": _changed(project.scoring.as_dict(), thresholds()),
        "execution": execution_form,
        **({"human": _human_form(project.human)} if project.human else {}),
        "provider_issues": issues,
        "notes": notes,
    }
