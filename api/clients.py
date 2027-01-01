"""The providers of a run: what a payload may name, and the guarded clients.

The registry is the one place that builds a client (see `core.registry`). A run
asks it for every client before its worker starts, so a destination nobody
confirmed is a 409 at the request and never a failed run.
"""

from typing import NamedTuple

from core.errors import ValidationError
from core.evaluator import JudgeQueue, judge_queues, run_mode
from core.kinds import EXCLUSIVE, PROVIDER_KINDS, is_cloud_model, placement
from core.locality import NETWORK, locate
from core.project import Project
from core.project import Provider as ProjectProvider
from core.provider import ProviderResolver
from core.registry import InvalidProvider, ProviderRecord, Registry
from core.registry import resolve_clients as core_resolve_clients

from .errors import ApiError


def known_providers(registry: Registry) -> dict[str, ProjectProvider]:
    """The connected providers as the records a project holds. No key."""
    return {
        record.id: ProjectProvider(record.id, record.kind, record.base_url)
        for record in registry.records()
    }


def record_of(registry: Registry, provider_id: str) -> ProviderRecord:
    """The record a payload names.

    Raises:
        ApiError: 400 if no such provider is connected.
    """
    try:
        return registry.get(provider_id)
    except InvalidProvider:
        raise ApiError(f"Unknown provider: {provider_id}.") from None


def leaves_machine(record: ProviderRecord, model: str) -> bool:
    """Whether the prompts sent to a model reach another machine: a cloud model
    behind an Ollama always does, any other model when its provider is on the
    network."""
    if PROVIDER_KINDS[record.kind].names_cloud and is_cloud_model(model):
        return True
    return locate(record.base_url, record.url_source).exposure == NETWORK


class RunFacts(NamedTuple):
    """What the registry knows about a run when it starts.

    Attributes:
        mode (str): `local` or `cloud`, see `core.evaluator.run_mode`.
        exposures (dict): Where each provider is reachable, by provider id.
        notes (list): What the run cannot do on its own, saved as warnings.
        queues (dict): See `core.evaluator.judge_queues`.
    """

    mode: str
    exposures: dict[str, str]
    notes: list[str]
    queues: dict[str, JudgeQueue] | None = None


def _unload_notes(records: dict[str, ProviderRecord], project: Project) -> list[str]:
    """A provider that shares hardware with the run, serves several of its models
    and cannot free memory on request: the models may end up in memory together."""
    models: dict[str, set[str]] = {}
    for provider_id, model in [
        *((j.provider, j.model) for j in project.judges),
        *((c.provider, c.model) for c in project.candidates),
    ]:
        models.setdefault(provider_id, set()).add(model)

    notes = []
    for provider_id, used in models.items():
        record = records[provider_id]
        where = placement(
            record.kind,
            locate(record.base_url, record.url_source),
            lane=record.lane,
        )
        if (
            where.lane == EXCLUSIVE
            and len(used) > 1
            and not PROVIDER_KINDS[record.kind].can_unload
        ):
            notes.append(
                f"{provider_id}: the server cannot free the memory of a model, so "
                f"the {len(used)} models of this run may share it"
            )
    return notes


def describe_run(registry: Registry, project: Project) -> RunFacts:
    """The mode of a run, where each of its providers is reachable and what the
    run cannot do on its own, as the registry sees them now."""
    records = {record.id: record for record in registry.records()}
    exposures = {
        provider.id: locate(
            records[provider.id].base_url, records[provider.id].url_source
        ).exposure
        for provider in project.providers
    }
    queues = judge_queues(
        {j.id: (records[j.provider], j.model) for j in project.judges},
        [records[c.provider] for c in project.candidates],
    )
    notes = _unload_notes(records, project)
    return RunFacts(run_mode(queues), exposures, notes, queues)


def resolve_clients(registry: Registry, project: Project) -> ProviderResolver:
    """Builds the guarded client of every provider of a project.

    Raises:
        ConfirmationRequired: A destination or a cloud route was not confirmed.
        ApiError: 400 if a model of a local runtime is not installed.
    """
    try:
        return core_resolve_clients(registry, project)
    except ValidationError as exc:
        raise ApiError(str(exc)) from None


def check_unchanged(registry: Registry, project: Project) -> None:
    """Refuses to resume a run whose providers are not what they were.

    Raises:
        ApiError: 409 if a provider is gone, or is another kind or at another
            address than when the run started.
    """
    known = known_providers(registry)
    for provider in project.providers:
        current = known.get(provider.id)
        if current is None:
            raise ApiError(
                f"Provider '{provider.id}' of this run is not connected any more.",
                409,
            )
        moved = provider.base_url is not None and provider.base_url != current.base_url
        if current.kind != provider.kind or moved:
            raise ApiError(
                f"Provider '{provider.id}' points elsewhere than when the run "
                "started: connect it as it was to resume.",
                409,
            )
