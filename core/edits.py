"""Edits of the project of a run that already has results: another judge, more or
fewer candidates.

Pure module: no I/O. Each function returns a new `Project`; `Store.change_judges`
and `Store.change_candidates` write it and decide what has to be done again.
"""

from collections.abc import Collection, Mapping, Sequence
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


def _providers(
    project: Project,
    candidates: Sequence[Candidate],
    judges: Sequence[Judge],
    extra: Sequence[Provider] = (),
) -> tuple[Provider, ...]:
    """The providers that the judge and the candidates name, and no others."""
    known = {provider.id: provider for provider in project.providers}
    for provider in extra:
        known.setdefault(provider.id, provider)
    used = {*(j.provider for j in judges), *(c.provider for c in candidates)}
    return tuple(provider for provider in known.values() if provider.id in used)


def with_judges(
    project: Project,
    judges: Sequence[Judge],
    reference_judge: str | None,
    summary_judge: str | None,
    known: Mapping[str, Provider],
) -> Project:
    """The project with other judges.

    Args:
        judges (Sequence[Judge]): All judges of the new project.
        reference_judge, summary_judge (str | None): Ids of judges, or off.
        known (Mapping): The connected providers by id, as project records.

    Raises:
        ProjectError: If a provider of a judge is not connected.
    """
    saved = {provider.id for provider in project.providers}
    extra = {}
    for judge in judges:
        if judge.provider not in saved:
            if judge.provider not in known:
                raise ProjectError(f"unknown provider '{judge.provider}'.")
            extra[judge.provider] = known[judge.provider]
    return replace(
        project,
        judges=tuple(judges),
        reference_judge=reference_judge,
        summary_judge=summary_judge,
        providers=_providers(
            project, project.candidates, judges, tuple(extra.values())
        ),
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
