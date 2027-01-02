"""The provider registry: connect, edit, test and confirm the servers of a run."""

from flask import Blueprint, jsonify, request

from core.kinds import PROVIDER_KINDS, is_cloud_model, placement
from core.locality import NETWORK, locate
from core.preflight import (
    STATE_DONE,
    check_models,
    run_candidate_preflight,
    run_preflight,
)
from core.provider import Provider
from core.registry import SECRET_DIR, ProviderRecord, Registry, secret_env
from core.secrets import SecretError

from .errors import ApiError
from .services import get_services
from .validation import json_object

bp = Blueprint("registry", __name__)

PROFILES = ("judge", "candidate")
_EDITABLE = ("base_url", "label", "lane", "price_in", "price_out")


def _key_view(registry: Registry, provider_id: str) -> dict:
    """Describes the key of a provider without failing the whole list."""
    try:
        source = registry.key_source(provider_id)
        last4 = registry.key_hint(provider_id)
        error = None
    except SecretError as e:
        source = SECRET_DIR
        last4 = ""
        error = e.reason
    return {
        "source": source,
        "last4": last4,
        "env": secret_env(provider_id),
        "secret_error": error,
    }


def _view(registry: Registry, record: ProviderRecord) -> dict:
    """The only form of a provider an API response may contain: no key."""
    location = locate(record.base_url, record.url_source)
    where = placement(record.kind, location, lane=record.lane)
    kind = PROVIDER_KINDS[record.kind]
    return {
        "id": record.id,
        "kind": record.kind,
        "label": record.label,
        "base_url": record.base_url,
        "source": record.source,
        "locked": record.locked,
        "exposure": location.exposure,
        "private": location.private,
        "lane": where.lane,
        "group": where.group,
        "lane_override": record.lane,
        "url_saved": record.url_saved,
        "confirmed": location.exposure != NETWORK
        or record.confirmed_url == location.url,
        "cloud_confirmed": record.cloud_confirmed if kind.names_cloud else None,
        "key": _key_view(registry, record.id),
        "price_in": record.price_in,
        "price_out": record.price_out,
        "can": {
            "list": kind.can_list,
            "load": kind.can_load,
            "unload": kind.can_unload,
            "meter": kind.can_meter,
        },
    }


def _kinds(records: list[ProviderRecord]) -> list[dict]:
    connected = {record.kind for record in records}
    return [
        {
            "name": name,
            "single": kind.single,
            "connected": name in connected,
            "addable": not (kind.single and name in connected),
        }
        for name, kind in PROVIDER_KINDS.items()
    ]


def _optional_body() -> dict:
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        raise ApiError("Invalid JSON payload")
    return data


@bp.get("/api/providers")
def list_providers():
    """Lists what is connected, and which kinds can be connected.

    Returns:
        Response: providers (no key in any), kinds (name,
            single, connected, addable) and problems (provider id -> why its
            environment variable was ignored).
    """
    registry = get_services().providers
    records = registry.records()
    return jsonify(
        {
            "providers": [_view(registry, record) for record in records],
            "kinds": _kinds(records),
            "problems": registry.env_problems(),
        }
    ), 200


@bp.post("/api/providers")
def add_provider():
    """Connects a provider.

    Expects id, kind and base_url, and optionally label, lane (`exclusive` or
    `parallel`), key, price_in and price_out (prices per million tokens, both or
    neither).

    Returns:
        Response: 201 with the provider, or a refusal with a `code`.
    """
    data = json_object()
    registry = get_services().providers
    record = registry.add(
        data.get("id"),
        data.get("kind"),
        data.get("base_url"),
        label=data.get("label"),
        lane=data.get("lane"),
        key=data.get("key"),
        price_in=data.get("price_in"),
        price_out=data.get("price_out"),
    )
    return jsonify({"provider": _view(registry, record)}), 201


@bp.patch("/api/providers/<provider_id>")
def edit_provider(provider_id: str):
    """Changes the fields that are sent: base_url, label, lane, price_in, price_out
    and key. An empty key keeps the saved one; a new base_url forgets it and is
    not confirmed. A provider of the environment takes base_url, label and lane
    too (a null drops the saved value and returns to the environment's) but no
    prices, and it cannot be removed.

    Returns:
        Response: The provider, or a refusal with a `code`.
    """
    data = json_object()
    registry = get_services().providers
    changes = {name: data[name] for name in _EDITABLE if name in data}
    record = registry.update(provider_id, changes, key=data.get("key"))
    return jsonify({"provider": _view(registry, record)}), 200


@bp.delete("/api/providers/<provider_id>")
def remove_provider(provider_id: str):
    """Disconnects a provider and forgets its saved key."""
    get_services().providers.remove(provider_id)
    return jsonify({"id": provider_id}), 200


@bp.post("/api/providers/<provider_id>/confirm")
def confirm_provider(provider_id: str):
    """Confirms where a provider sends its calls.

    The body is optional: {"what": "url"} (the default) confirms the address,
    {"what": "cloud"} confirms that the cloud models of an Ollama provider send
    their prompts to ollama.com.

    Returns:
        Response: The provider, or a refusal with a `code`.
    """
    data = _optional_body()
    registry = get_services().providers
    record = registry.confirm(provider_id, data.get("what", "url"))
    return jsonify({"provider": _view(registry, record)}), 200


@bp.get("/api/providers/<provider_id>/models")
def provider_models(provider_id: str):
    """Lists the models of a provider.

    Nothing is sent to a destination that is not confirmed: that is a 409
    `confirmation_required`. `cloud` is true for a model that an Ollama provider
    runs in the cloud.

    Returns:
        Response: {"models": [{"name", "cloud"}]}; empty if the server does not
            answer (use the test to see why).
    """
    registry = get_services().providers
    record = registry.get(provider_id)
    client = registry.client(provider_id)
    cloud_names = PROVIDER_KINDS[record.kind].names_cloud
    models = [
        {"name": name, "cloud": cloud_names and is_cloud_model(name)}
        for name in client.get_models()
    ]
    return jsonify({"models": models}), 200


def _unload_after_test(
    provider: Provider, kind: str, model: str | None, report: dict
) -> list[str]:
    """Frees the model a test may have loaded, so the test leaves the server as it
    found it. A run is different: it keeps a model loaded for all its questions.

    Nothing was loaded without a model or when the model list failed, and a cloud
    model is never in the memory of the server.

    Returns:
        list[str]: A warning when the model could not be unloaded.
    """
    spec = PROVIDER_KINDS[kind]
    listed = any(
        check["key"] == "models" and check["state"] == STATE_DONE
        for check in report["checks"]
    )
    if (
        model is None
        or not listed
        or not spec.can_unload
        or (spec.names_cloud and is_cloud_model(model))
    ):
        return []
    if provider.unload(model):
        return []
    return [f"{model} stays loaded: unloading it after the test failed"]


@bp.post("/api/providers/<provider_id>/test")
def check_provider(provider_id: str):
    """Tests a provider. The key never comes from the request.

    The body is optional. Without a `model` only the model list is asked for,
    which is the check of a backend that is just being connected. With a model,
    `profile` picks the check: `candidate` (an answer, streaming, usage; the
    default) or `judge` (structured output,
    seed and temperature). A model the test loaded is unloaded afterwards, so the
    test leaves the server as it found it.

    Returns:
        Response: ok, checks (see core/preflight.py), version and warnings
            (what is wrong with the way the server was started, and a model
            that could not be unloaded).
    """
    data = _optional_body()
    model = data.get("model")
    if model is not None and (not isinstance(model, str) or not model.strip()):
        raise ApiError("Field 'model' must be a model name.")

    registry = get_services().providers
    record = registry.get(provider_id)
    profile = data.get("profile", "candidate")
    if profile not in PROFILES:
        raise ApiError("Field 'profile' must be 'judge' or 'candidate'.")

    name = model.strip() if model else None
    provider = registry.client(provider_id, models=[name] if name else ())
    if name is None:
        report = check_models(provider)
    elif profile == "judge":
        report = run_preflight(provider, name)
    else:
        report = run_candidate_preflight(provider, name)
    leftover = _unload_after_test(provider, record.kind, name, report)
    return jsonify(
        {
            **report,
            "version": provider.get_version(),
            "warnings": [*provider.warnings(), *leftover],
        }
    ), 200
