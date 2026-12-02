"""How the judge is called: the sampling options of every judge call.

Pure module: no I/O and no model calls. The run, the request preview, the
estimate and the connection check all read these values from here, so none of
them has to import the evaluation pipeline.
"""

from .provider import KEEP_ALIVE, split_params
from .settings import SCOPE_JUDGE, scope_defaults

JUDGE_PARAMS = scope_defaults(SCOPE_JUDGE)


def judge_options(attempt: int = 0, params: dict | None = None) -> dict:
    """Deterministic judge options. The seed changes per attempt, because an
    identical retry at temperature 0 would return the identical reply.

    Args:
        attempt (int, optional): 0 for the first try.
        params (dict, optional): The parameters of the judge of a project.
            Defaults to `JUDGE_PARAMS`.
    """
    _, options = split_params(JUDGE_PARAMS if params is None else params)
    if "seed" in options:
        options["seed"] += attempt
    return options


def judge_kwargs(
    system_prompt: str,
    attempt: int = 0,
    format=None,
    params: dict | None = None,
) -> dict:
    """What every judge call sends besides the prompt.

    One place for the run and for the request preview, so they cannot drift.
    """
    think, _ = split_params(JUDGE_PARAMS if params is None else params)
    return {
        "system_prompt": system_prompt,
        "format": format,
        "think": False if think is None else think,
        "options": judge_options(attempt, params),
        "keep_alive": KEEP_ALIVE,
    }
