"""What a run will do, before it starts: the budget and the request preview."""

import json
import shlex

from flask import Blueprint, jsonify

from core.budget import cost_of
from core.budget import estimate as estimate_budget
from core.form import judges_of
from core.judge import judge_kwargs
from core.openai_client import OpenAIClient
from core.project import ProjectError
from core.prompts import GRADE_SCHEMA, GRADER_SYSTEM, build_grading_prompt

from .clients import leaves_machine, record_of
from .errors import ApiError
from .services import get_services
from .validation import evaluation_payload

bp = Blueprint("estimate", __name__)


@bp.post("/api/budget")
def get_budget():
    """Estimates the work of the judges for a run, before it starts.

    Takes the same payload as /api/evaluate. Judge calls are counted; tokens
    are a low/high range. The cost of a judge is set only when its provider has
    prices, and the total only when every judge has them. Nothing is sent
    anywhere.

    Returns:
        Response: judge_calls, tokens, sent_chars, leaves_machine (prompts go
            to another machine), cost (low/high, or null) and `judges`, the same
            for each judge with its id; or a 400 response describing what is
            wrong with the payload.
    """
    svc = get_services()
    data = evaluation_payload()
    try:
        judges = judges_of(data)
        result = estimate_budget(data)
    except ProjectError as e:
        raise ApiError(e.message) from e

    for judge, share in zip(judges, result["judges"]):
        record = record_of(svc.providers, judge.provider)
        share["leaves_machine"] = leaves_machine(record, judge.model)
        share["cost"] = cost_of(share["tokens"], record.price_in, record.price_out)
    costs = [share["cost"] for share in result["judges"]]
    total = None
    if costs and None not in costs:
        total = {
            side: round(sum(c[side] for c in costs), 4) for side in ("low", "high")
        }

    return jsonify(
        {
            **result,
            "leaves_machine": any(s["leaves_machine"] for s in result["judges"]),
            "cost": total,
        }
    ), 200


@bp.post("/api/preview")
def get_preview():
    """Shows the real shape of one grading call, before the run starts.

    Takes the payload of /api/evaluate and an optional judge_id (default: the
    first judge). The request is built by the client that
    will send it, with placeholders for the question, the reference and the
    answer. No model names of the candidates and no key: the key is shown as
    `***` and the curl line reads it from $API_KEY. A destination that was not
    confirmed is a 409 here too.

    Returns:
        Response: method, url, headers, body, curl and leaves_machine; or a 400
            response describing what is wrong with the payload.
    """
    svc = get_services()
    data = evaluation_payload()

    try:
        judges = judges_of(data)
    except ProjectError as e:
        raise ApiError(e.message) from e
    wanted = data.get("judge_id")
    judge = next((j for j in judges if wanted in (None, j.id)), None)
    if judge is None:
        raise ApiError("There is no such judge to preview.")
    record = record_of(svc.providers, judge.provider)
    provider = svc.providers.client(record.id, models=[judge.model])
    sends_key = isinstance(provider, OpenAIClient) and bool(provider.api_key)

    prompt = build_grading_prompt(
        "<question>",
        "<reference answer>",
        (data.get("base_rationale") or "").strip(),
        (data["test_cases"][0].get("specific_rationale") or "").strip(),
        "<candidate answer>",
    )
    url, body = provider.build_request(
        judge.model,
        prompt,
        **judge_kwargs(GRADER_SYSTEM, format=GRADE_SCHEMA, params=judge.params),
    )
    headers = {"Content-Type": "application/json"}
    curl_auth = ""
    if sends_key:
        headers["Authorization"] = "Bearer ***"
        curl_auth = ' \\\n  -H "Authorization: Bearer $API_KEY"'
    curl = (
        f"curl -X POST {shlex.quote(url)} \\\n"
        "  -H 'Content-Type: application/json'"
        f"{curl_auth} \\\n"
        f"  -d {shlex.quote(json.dumps(body, ensure_ascii=False))}"
    )
    return jsonify(
        {
            "method": "POST",
            "url": url,
            "headers": headers,
            "body": body,
            "curl": curl,
            "leaves_machine": leaves_machine(record, judge.model),
        }
    ), 200
