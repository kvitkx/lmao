"""Checks of what a request carries, shared by several endpoints."""

import re

from flask import request

from core.registry import ID_RE

from .errors import ApiError

_SAFE_TAG_RE = re.compile(r"[^a-zA-Z0-9_-]")
_OPTIONAL_TEXT_FIELDS = ("id", "tag", "specific_rationale", "reference")
_OBJECT_FIELDS = ("candidate_params", "scoring", "execution")


def sanitize_tag(tag, fallback="run", max_length=40):
    """Strip anything unsafe for a filesystem path segment."""
    if not isinstance(tag, str) or not tag.strip():
        return fallback
    cleaned = _SAFE_TAG_RE.sub("_", tag.strip())[:max_length]
    return cleaned or fallback


def _is_provider_id(value) -> bool:
    return isinstance(value, str) and ID_RE.fullmatch(value) is not None


def _is_name(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _candidates_error(candidates, default_provider) -> str | None:
    """The first problem of `candidates`: model names, or entries."""
    shape = (
        "Field 'candidates' must be a non-empty list of model names "
        "or of candidate objects."
    )
    if not isinstance(candidates, list) or not candidates:
        return shape
    if all(_is_name(item) for item in candidates):
        if _is_provider_id(default_provider):
            return None
        return "Field 'candidate_provider' must be the id of a connected provider."
    if not all(isinstance(item, dict) for item in candidates):
        return shape
    if default_provider is not None and not _is_provider_id(default_provider):
        return "Field 'candidate_provider' must be the id of a connected provider."

    ids = set()
    for entry in candidates:
        if not _is_name(entry.get("model")):
            return "Every candidate needs a 'model' name."
        # null means the same as an omitted field.
        entry = {key: value for key, value in entry.items() if value is not None}
        if not all(isinstance(entry.get(key, ""), str) for key in ("id", "label")):
            return "The 'id' and 'label' of a candidate must be strings."
        if not isinstance(entry.get("params", {}), dict):
            return "The 'params' of a candidate must be an object."
        if not _is_provider_id(entry.get("provider", default_provider)):
            return "Every candidate needs a 'provider' id, or set 'candidate_provider'."
        if entry.get("id"):
            if entry["id"] in ids:
                return f"Duplicate candidate id '{entry['id']}'."
            ids.add(entry["id"])
    return None


def judges_error(data: dict) -> str | None:
    """The first problem of the shape of `judges` and of the two roles."""
    judges = data.get("judges")
    if not isinstance(judges, list):
        return "Field 'judges' must be a list of judge objects."
    for entry in judges:
        if not isinstance(entry, dict) or not _is_name(entry.get("model")):
            return "Every judge needs a 'model' name."
        if not _is_provider_id(entry.get("provider")):
            return "Every judge needs a 'provider' id."
        if not isinstance(entry.get("id") or "", str):
            return "The 'id' of a judge must be a string."
        if not isinstance(entry.get("params") or {}, dict):
            return "The 'params' of a judge must be an object."
    for role in ("reference_judge", "summary_judge"):
        if not isinstance(data.get(role) or "", str):
            return f"Field '{role}' must be a judge id or null."
    return None


def validate_payload(data: dict) -> str | None:
    """Checks the shape of an evaluation request.

    Args:
        data (dict): The parsed JSON payload.

    Returns:
        str | None: A description of the first problem, or None if valid.
    """
    candidates = data.get("candidates")
    test_cases = data.get("test_cases")

    error = judges_error(data)
    if error:
        return error
    error = _candidates_error(candidates, data.get("candidate_provider"))
    if error:
        return error
    if (
        not isinstance(test_cases, list)
        or not test_cases
        or not all(
            isinstance(case, dict)
            and isinstance(case.get("question"), str)
            and case["question"].strip()
            for case in test_cases
        )
    ):
        return "Field 'test_cases' must be a non-empty list of objects with a question."
    if not isinstance(data.get("base_rationale", ""), str) or not all(
        isinstance(case.get(field, ""), str)
        for case in test_cases
        for field in _OPTIONAL_TEXT_FIELDS
    ):
        return "Text fields must be strings."
    for field in _OBJECT_FIELDS:
        value = data.get(field)
        if value is not None and not isinstance(value, dict):
            return f"Field '{field}' must be an object."
    return None


def json_object() -> dict:
    """The JSON body of the request, which must be an object.

    Raises:
        ApiError: If the body is JSON but not an object.
    """
    data = request.json
    if not isinstance(data, dict):
        raise ApiError("Invalid JSON payload")
    return data


def evaluation_payload() -> dict:
    """The validated body of /api/evaluate, /api/budget and /api/preview.

    Raises:
        ApiError: If the body is empty, not an object or not a valid request.
    """
    data = json_object()
    if not data:
        raise ApiError("Invalid JSON payload")
    error = validate_payload(data)
    if error:
        raise ApiError(error)
    return data
