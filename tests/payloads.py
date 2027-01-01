"""Short evaluation payloads for the tests."""


def judged(payload: dict) -> dict:
    """The payload with `judge`, `judge_provider` and `judge_params` turned into
    one judge that has both roles. Keys of the payload win over these roles."""
    payload = dict(payload)
    entry = {
        "model": payload.pop("judge", "j"),
        "provider": payload.pop("judge_provider", "local"),
    }
    params = payload.pop("judge_params", None)
    if params is not None:
        entry["params"] = params
    return {
        "judges": [entry],
        "reference_judge": "judge",
        "summary_judge": "judge",
        **payload,
    }
