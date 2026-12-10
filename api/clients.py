"""The providers of a run: what a payload may name, and the guarded clients.

The registry is the one place that builds a client (see `core.registry`). A run
asks it for every client before its worker starts, so a destination nobody
confirmed is a 409 at the request and never a failed run.
"""

from core.evaluator import MODE_CLOUD, MODE_LOCAL
from core.kinds import PARALLEL, PROVIDER_KINDS, is_cloud_model, placement
from core.locality import NETWORK, locate
from core.project import Project
from core.project import Provider as ProjectProvider
from core.provider import ProviderResolver
from core.registry import InvalidProvider, ProviderRecord, Registry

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
    return locate(record.base_url, record.source).exposure == NETWORK


def run_mode(record: ProviderRecord, model: str) -> str:
    """`cloud` when the judge runs beside the candidates instead of sharing
    their hardware, else `local`. A snapshot for the report."""
    lane = placement(record.kind, locate(record.base_url, record.source), model).lane
    return MODE_CLOUD if lane == PARALLEL else MODE_LOCAL


def describe_run(registry: Registry, project: Project) -> tuple[str, dict[str, str]]:
    """The mode of a run and where each of its providers is reachable, as the
    registry sees them now."""
    records = {record.id: record for record in registry.records()}
    judge = project.judge
    exposures = {
        provider.id: locate(
            records[provider.id].base_url, records[provider.id].source
        ).exposure
        for provider in project.providers
    }
    return run_mode(records[judge.provider], judge.model), exposures


def resolve_clients(registry: Registry, project: Project) -> ProviderResolver:
    """Builds the guarded client of every provider of a project.

    Raises:
        ConfirmationRequired: A destination or a cloud route was not confirmed.
        ApiError: 400 if a model of a local runtime is not installed.
    """
    models: dict[str, list[str]] = {provider.id: [] for provider in project.providers}
    models[project.judge.provider].append(project.judge.model)
    for candidate in project.candidates:
        models[candidate.provider].append(candidate.model)

    clients = {}
    missing: list[str] = []
    for provider in project.providers:
        used = list(dict.fromkeys(models[provider.id]))
        client = registry.client(provider.id, models=used)
        clients[provider.id] = client
        if PROVIDER_KINDS[provider.kind].verify_models:
            installed = client.get_models()
            missing += [model for model in used if model not in installed]
    if missing:
        raise ApiError(f"Models are not installed: {', '.join(missing)}.")
    return ProviderResolver(clients)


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
