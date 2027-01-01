"""Edits of the project of a run that already has results: another judge, more or
fewer candidates.

Pure module: no I/O. Each function returns a new `Project`; `Store.change_judge`
and `Store.change_candidates` write it and decide what has to be done again.
"""

from collections.abc import Collection, Sequence
from dataclasses import replace

from .project import (
    MAX_CANDIDATES,
    MAX_NAME_CHARS,
    Candidate,
    Judge,
    Project,
    ProjectError,
    Provider,
)

REGRADE_ALL = "regrade_all"
GRADE_REMAINING = "grade_remaining"
GRADE_MODES = (REGRADE_ALL, GRADE_REMAINING)


def _providers(
    project: Project,
    candidates: Sequence[Candidate],
    judges: Sequence[Judge],
    extra: Provider | None = None,
) -> tuple[Provider, ...]:
    """The providers that the judge and the candidates name, and no others."""
    known = {provider.id: provider for provider in project.providers}
    if extra is not None:
        known.setdefault(extra.id, extra)
    used = {*(j.provider for j in judges), *(c.provider for c in candidates)}
    return tuple(provider for provider in known.values() if provider.id in used)


def with_judge(
    project: Project, provider: Provider, model: str, params: dict
) -> Project:
    """The project with another judge.

    Args:
        provider (Provider): The connected provider that serves the new judge.
        model (str): The judge model.
        params (dict): The parameters of the judge, all of them.

    Raises:
        ProjectError: If the model name is empty or too long, or the run does
            not have exactly one judge.
    """
    if len(project.judges) != 1:
        raise ProjectError("only the judge of a run with one judge can change.")
    name = model.strip()
    if not name or len(name) > MAX_NAME_CHARS:
        raise ProjectError(f"the judge model must be 1 to {MAX_NAME_CHARS} characters.")
    judge = Judge(
        id=project.judges[0].id, provider=provider.id, model=name, params=dict(params)
    )
    return replace(
        project,
        judges=(judge,),
        providers=_providers(project, project.candidates, (judge,), provider),
    )


def with_candidates(
    project: Project, models: Sequence[str], taken: Collection[str]
) -> Project:
    """The project with more candidates, on the provider of the others and with
    their parameters, so that the data stays comparable.

    Args:
        models (Sequence[str]): The models to add; one that is already a
            candidate is skipped.
        taken (Collection[str]): Candidate ids that must not be used again.

    Raises:
        ProjectError: If nothing is new or there would be too many candidates.
    """
    base = project.candidates[0]
    labels = {candidate.label for candidate in project.candidates}
    names = [
        name
        for name in dict.fromkeys(model.strip() for model in models)
        if name and name not in labels
    ]
    if not names:
        raise ProjectError("these models are already candidates of the run.")
    if any(len(name) > MAX_NAME_CHARS for name in names):
        raise ProjectError(f"a model name is too long (max {MAX_NAME_CHARS}).")
    if len(project.candidates) + len(names) > MAX_CANDIDATES:
        raise ProjectError(f"too many candidates (max {MAX_CANDIDATES}).")

    used = set(taken) | {candidate.id for candidate in project.candidates}
    added = []
    number = 0
    for name in names:
        while True:
            number += 1
            if f"c{number}" not in used:
                break
        used.add(f"c{number}")
        added.append(
            Candidate(
                id=f"c{number}",
                provider=base.provider,
                model=name,
                label=name,
                params=dict(base.params),
                backend_options=dict(base.backend_options),
            )
        )
    return replace(project, candidates=(*project.candidates, *added))


def without_candidate(project: Project, candidate_id: str) -> Project:
    """The project without one candidate.

    Raises:
        ProjectError: If there is no such candidate or it is the last one.
    """
    left = tuple(c for c in project.candidates if c.id != candidate_id)
    if len(left) == len(project.candidates):
        raise ProjectError(f"unknown candidate '{candidate_id}'.")
    if not left:
        raise ProjectError("a run needs at least one candidate.")
    return replace(
        project, candidates=left, providers=_providers(project, left, project.judges)
    )
