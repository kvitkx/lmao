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
        Kind("ollama", True, False, True, True, True, True, EXCLUSIVE, single=True),
        # The models run in Ollama's cloud: nothing to load, free or meter.
        Kind(
            "ollama_cloud",
            True,
            False,
            False,
            False,
            False,
            True,
            PARALLEL,
            single=True,
        ),
        # /models reports the size of a loaded model but not its memory.
        Kind("llama_cpp", True, True, True, False, True, True, EXCLUSIVE, single=True),
        Kind("openai_compat", True, False, False, False, True, True),
    )
}


def placement(kind: str, location: Location) -> Placement:
    """Where a provider of a kind at an address runs.

    Args:
        kind (str): A key of `PROVIDER_KINDS`.
        location (Location): The result of `locate` for its base URL.

    Returns:
        Placement: The lane, and for an exclusive provider the group it shares.
    """
    lane = PROVIDER_KINDS[kind].lane
    if lane is None:
        lane = EXCLUSIVE if location.private else PARALLEL
    return Placement(lane, location.group if lane == EXCLUSIVE else None)
