"""What each kind of provider can do, and where its calls may overlap.

Pure module: no I/O. The capabilities are facts about the server software; for
llama.cpp they come from the captured replies in tests/fixtures/llamacpp/.

A lane says whether the calls of a provider may overlap with the calls of the
others. An `exclusive` provider shares hardware with the models of the run, so
the providers of one group (see `Location.group`) are used one after another and
one model is in memory at a time. A `parallel` provider runs elsewhere, so its
calls may overlap with anything.
"""

from dataclasses import dataclass
from typing import NamedTuple

from .locality import Location

EXCLUSIVE = "exclusive"
PARALLEL = "parallel"


def is_cloud_model(model: str) -> bool:
    """Whether Ollama runs a model in its cloud instead of on this machine.

    Ollama names such models `...-cloud` or `...:cloud`. A cloud model copied
    under another name loses the suffix and counts as local: a known limit.
    """
    return model.lower().endswith((":cloud", "-cloud"))


@dataclass(frozen=True)
class Kind:
    """What a kind of provider can do.

    Attributes:
        name (str): The kind, as a provider record names it.
        can_list (bool): Lists the models it serves.
        can_load (bool): Loads a model on request. Ollama loads on first use.
        can_unload (bool): Frees the memory of a model on request.
        can_meter (bool): Reports the memory a loaded model takes.
        candidate (bool): May be the runtime of the candidates of a run.
        judge (bool): May serve the judge.
        lane (str | None): The lane of every provider of this kind, or None when
            the address decides.
        single (bool): At most one provider of this kind can be connected.
        names_cloud (bool): A model named `...-cloud` or `...:cloud` runs in a
            cloud behind this provider, whatever the provider's own address is.
    """

    name: str
    can_list: bool
    can_load: bool
    can_unload: bool
    can_meter: bool
    candidate: bool
    judge: bool
    lane: str | None = None
    single: bool = False
    names_cloud: bool = False


class Placement(NamedTuple):
    """Where a provider runs in a plan.

    Attributes:
        lane (str): `EXCLUSIVE` or `PARALLEL`.
        group (str | None): The hardware an exclusive provider shares, or None.
    """

    lane: str
    group: str | None


PROVIDER_KINDS = {
    kind.name: kind
    for kind in (
        Kind(
            "ollama",
            can_list=True,
            can_load=False,
            can_unload=True,
            can_meter=True,
            candidate=True,
            judge=True,
            lane=EXCLUSIVE,
            single=True,
            names_cloud=True,
        ),
        # The direct API of ollama.com: the models run in Ollama's cloud, so
        # there is nothing to load, free or meter.
        Kind(
            "ollama_cloud",
            can_list=True,
            can_load=False,
            can_unload=False,
            can_meter=False,
            candidate=False,
            judge=True,
            lane=PARALLEL,
            single=True,
        ),
        # /models reports the size of a loaded model but not its memory.
        Kind(
            "llama_cpp",
            can_list=True,
            can_load=True,
            can_unload=True,
            can_meter=False,
            candidate=True,
            judge=True,
            lane=EXCLUSIVE,
            single=True,
        ),
        Kind(
            "openai_compat",
            can_list=True,
            can_load=False,
            can_unload=False,
            can_meter=False,
            candidate=True,
            judge=True,
        ),
    )
}


def placement(kind: str, location: Location, model: str | None = None) -> Placement:
    """Where a provider of a kind at an address runs.

    Args:
        kind (str): A key of `PROVIDER_KINDS`.
        location (Location): The result of `locate` for its base URL.
        model (str, optional): The model about to run. A cloud model behind an
            Ollama provider runs in the parallel lane, whatever the address.

    Returns:
        Placement: The lane, and for an exclusive provider the group it shares.
    """
    spec = PROVIDER_KINDS[kind]
    if spec.names_cloud and model is not None and is_cloud_model(model):
        return Placement(PARALLEL, None)
    lane = spec.lane
    if lane is None:
        lane = EXCLUSIVE if location.private else PARALLEL
    return Placement(lane, location.group if lane == EXCLUSIVE else None)
