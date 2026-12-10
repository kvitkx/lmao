"""
Unit tests for the parameters of a run, question ids and the project file in the UI.
"""

import json
from unittest.mock import MagicMock, patch

import pytest

from core.ollama_client import OllamaClient
from core.project import (
    Execution,
    ProjectError,
    Provider,
    build_project,
    definition_sha256,
    form_of,
    parse_project,
    portable,
    to_text,
)

HEADER = {"type": "lmao", "format": 1}
PROVIDER = {"type": "provider", "id": "local", "kind": "ollama"}
JUDGE = {"type": "judge", "provider": "local", "model": "j"}
CANDIDATE = {"type": "candidate", "id": "c1", "provider": "local", "model": "m"}
QUESTION = {"type": "question", "id": "q1", "question": "Q?"}
PROVIDERS = {
    "local": Provider("local", "ollama", "http://localhost:11434"),
    "remote": Provider("remote", "openai_compat", "https://api.example.com/v1"),
}


def _payload(**overrides):
    payload = {
        "judge_provider": "local",
        "judge": "j",
        "candidate_provider": "local",
        "candidates": ["m", "n"],
        "base_rationale": "Be strict.",
        "test_cases": [
            {"question": "Q1"},
            {
                "question": "Q2",
                "tag": "t",
                "reference": "A",
                "specific_rationale": "R",
            },
        ],
    }
    payload.update(overrides)
    return payload


def _build(**overrides):
    return build_project(_payload(**overrides), PROVIDERS)


def _text(*records):
    return "\n".join(json.dumps(r) for r in records) + "\n"


def _ids(project):
    return [q.id for q in project.questions]


# --- question ids -----------------------------------------------------------


def test_questions_without_an_id_are_numbered():
    assert _ids(_build()) == ["q1", "q2"]


def test_an_explicit_id_is_kept_and_the_numbering_goes_around_it():
    cases = [
        {"id": "q2", "question": "A"},
        {"question": "B"},
        {"id": "astronomy", "question": "C"},
        {"question": "D"},
    ]

    project = _build(test_cases=cases)

    assert _ids(project) == ["q2", "q3", "astronomy", "q4"]


@pytest.mark.parametrize(
    "cases, fragment",
    [
        (
            [{"id": "a", "question": "A"}, {"id": "a", "question": "B"}],
            "duplicate question id 'a'",
        ),
        ([{"id": "Bad Id", "question": "A"}], "'id' must be an id"),
    ],
)
def test_a_bad_question_id_is_refused(cases, fragment):
    with pytest.raises(ProjectError, match=fragment):
        _build(test_cases=cases)


# --- parameters of a run ----------------------------------------------------


def test_changed_parameters_go_on_top_of_the_defaults():
    project = _build(candidate_params={"temperature": 0.2}, judge_params={"seed": 7})

    assert project.candidates[0].params == {
        "max_output_tokens": 1000,
        "think": False,
        "temperature": 0.2,
    }
    assert project.judge.params["seed"] == 7
    assert project.judge.params["temperature"] == 0


@pytest.mark.parametrize(
    "overrides, fragment",
    [
        ({"candidate_params": {"top_z": 1}}, "unknown parameter 'top_z'"),
        ({"candidate_params": {"top_p": 2}}, "'top_p'"),
        ({"judge_params": []}, "'judge_params' must be an object"),
        ({"scoring": {"oops": 1}}, "unknown scoring field 'oops'"),
        ({"scoring": {"pass_rate": 2}}, "'pass_rate'"),
        ({"execution": {"oops": 1}}, "unknown execution field 'oops'"),
        ({"execution": {"retries": -1}}, "'retries'"),
    ],
)
def test_a_parameter_the_registry_does_not_accept_is_refused(overrides, fragment):
    with pytest.raises(ProjectError, match=fragment):
        _build(**overrides)


def test_scoring_and_execution_of_the_form_win_over_the_server_limits():
    project = build_project(
        _payload(
            scoring={"pass_min_score": 80}, execution={"retries": 1, "workers": 8}
        ),
        PROVIDERS,
        Execution(workers=2, timeout_s=300),
    )

    assert project.scoring.pass_min_score == 80
    assert (
        project.execution.workers,
        project.execution.timeout_s,
        project.execution.retries,
    ) == (8, 300, 1)


# --- a project as a form ----------------------------------------------------


def test_a_project_becomes_a_form_and_the_form_the_same_project():
    payload = _payload(
        test_cases=[
            {"id": "en-fact", "question": "Q1", "tag": "astronomy"},
            {"question": "Q2", "reference": "A"},
        ],
        candidate_params={"temperature": 0.2},
        judge_params={"seed": 1},
        scoring={"pass_min_score": 80},
        execution={"retries": 1},
    )
    project = build_project(payload, PROVIDERS)

    form = form_of(project, PROVIDERS)

    assert (form["judge_provider"], form["candidate_provider"]) == ("local", "local")
    assert form["candidates"] == ["m", "n"]
    assert form["candidate_params"] == {"temperature": 0.2}
    assert form["judge_params"] == {"seed": 1}
    assert form["scoring"] == {"pass_min_score": 80}
    assert form["execution"] == {"retries": 1}
    assert form["provider_issues"] == {"local": "bound"}
    assert [c["id"] for c in form["test_cases"]] == ["en-fact", "q2"]
    assert [c["tag"] for c in form["test_cases"]] == ["astronomy", ""]
    assert build_project(form, PROVIDERS) == project
    assert parse_project(to_text(project)) == project


def test_the_form_of_a_judge_on_another_provider_round_trips():
    project = _build(judge_provider="remote")

    form = form_of(project, PROVIDERS)

    assert form["judge_provider"] == "remote"
    assert form["provider_issues"] == {"remote": "bound", "local": "bound"}
    assert build_project(form, PROVIDERS) == project


def _file(local=None):
    provider = {**PROVIDER, **(local or {})}
    return parse_project(_text(HEADER, provider, JUDGE, CANDIDATE, QUESTION))


@pytest.mark.parametrize(
    "local, known, expected",
    [
        (None, PROVIDERS, "bound"),
        ({"base_url": "http://localhost:11434"}, PROVIDERS, "bound"),
        ({"base_url": "http://other:11434"}, PROVIDERS, "conflict"),
        (None, {"local": Provider("local", "llama_cpp", "http://x:1")}, "conflict"),
        (None, {}, "missing"),
        (None, {"other": PROVIDERS["local"]}, "missing"),
    ],
)
def test_a_provider_of_a_file_is_bound_in_conflict_or_missing(local, known, expected):
    form = form_of(_file(local), known)

    assert form["provider_issues"] == {"local": expected}


def test_the_workers_and_timeout_of_a_file_are_noted_not_taken():
    text = _text(
        HEADER,
        PROVIDER,
        JUDGE,
        CANDIDATE,
        QUESTION,
        {"type": "execution", "workers": 4, "timeout_s": 60, "retries": 1},
    )

    form = form_of(parse_project(text), PROVIDERS)

    assert form["execution"] == {"retries": 1}
    assert len(form["notes"]) == 1


@pytest.mark.parametrize(
    "extra, fragment",
    [
        (
            [
                {
                    "type": "provider",
                    "id": "api",
                    "kind": "openai_compat",
                    "base_url": "https://x/v1",
                },
                {"type": "candidate", "id": "c2", "provider": "api", "model": "x"},
            ],
            "more than one provider",
        ),
        (
            [{**CANDIDATE, "id": "c2", "label": "m again"}],
            "used by two candidates",
        ),
        (
            [{**CANDIDATE, "id": "c2", "model": "n", "params": {"seed": 3}}],
            "different parameters",
        ),
        (
            [
                {
                    **CANDIDATE,
                    "id": "c2",
                    "model": "n",
                    "backend_options": {"ollama": {"num_batch": 1}},
                }
            ],
            "backend_options",
        ),
    ],
)
def test_a_project_the_form_cannot_show_is_refused(extra, fragment):
    project = parse_project(_text(HEADER, PROVIDER, JUDGE, CANDIDATE, QUESTION, *extra))

    with pytest.raises(ProjectError, match=fragment):
        form_of(project, PROVIDERS)


def test_a_portable_project_leaves_out_the_address_of_a_single_runtime_only():
    project = _build(judge_provider="remote")

    shared = portable(project)
    text = to_text(shared)

    assert [p.base_url for p in shared.providers] == [
        None,
        "https://api.example.com/v1",
    ]
    assert "localhost" not in text
    assert parse_project(text) == shared
    assert definition_sha256(shared) == definition_sha256(project)


# --- the endpoints ----------------------------------------------------------


def test_export_returns_the_text_of_the_project_without_the_local_address(
    client, local
):
    response = client.post("/api/project/export", json=_payload())

    assert response.status_code == 200
    body = response.get_json()
    assert body["filename"] == "lmao-project.jsonl"
    assert parse_project(body["text"]) == portable(_build())
    assert "base_url" not in body["text"]


def test_export_keeps_the_address_of_an_api_and_never_the_key(client, local, remote):
    response = client.post(
        "/api/project/export", json=_payload(judge_provider="remote")
    )

    text = response.get_json()["text"]
    assert "https://api.example.com/v1" in text
    assert "sk-secret" not in text
    assert "localhost" not in text


def test_export_needs_a_valid_form_and_connected_providers(client, local):
    assert client.post("/api/project/export", json={}).status_code == 400
    assert (
        client.post("/api/project/export", json=_payload(candidates=[])).status_code
        == 400
    )
    unknown = client.post("/api/project/export", json=_payload(judge_provider="nope"))
    assert unknown.status_code == 400
    assert "unknown provider 'nope'" in unknown.get_json()["error"]


def test_import_returns_the_form_and_how_its_providers_stand(client, local):
    text = to_text(portable(_build()))

    response = client.post("/api/project/import", json={"text": text})

    assert response.status_code == 200
    form = response.get_json()
    assert form["candidates"] == ["m", "n"]
    assert form["base_rationale"] == "Be strict."
    assert form["provider_issues"] == {"local": "bound"}
    assert form["notes"] == []


def test_import_connects_nothing_and_says_what_is_missing(client, services):
    text = to_text(_build())

    response = client.post("/api/project/import", json={"text": text})

    assert response.get_json()["provider_issues"] == {"local": "missing"}
    assert services.providers.records() == []


def test_import_never_binds_a_key_to_an_address_that_came_from_a_file(client, remote):
    elsewhere = {
        **PROVIDERS,
        "remote": Provider("remote", "openai_compat", "https://evil.example.com/v1"),
    }
    project = build_project(_payload(judge_provider="remote"), elsewhere)

    response = client.post("/api/project/import", json={"text": to_text(project)})

    assert response.get_json()["provider_issues"]["remote"] == "conflict"


def test_import_names_the_line_of_a_problem(client):
    response = client.post("/api/project/import", json={"text": "not json\n"})

    assert response.status_code == 400
    assert response.get_json()["error"].startswith("line 1: ")


@pytest.mark.parametrize("body", [{}, {"text": 5}, {"text": "  "}])
def test_import_needs_the_text_of_a_file(client, body):
    assert client.post("/api/project/import", json=body).status_code == 400


def test_import_refuses_a_huge_file(client, monkeypatch):
    monkeypatch.setattr("api.project_file.MAX_PROJECT_CHARS", 10)

    response = client.post("/api/project/import", json={"text": "x" * 11})

    assert response.status_code == 400
    assert "too large" in response.get_json()["error"]


@pytest.mark.parametrize(
    "overrides",
    [
        {"candidate_params": []},
        {"scoring": 5},
        {"test_cases": [{"question": "Q", "id": 5}]},
    ],
)
def test_evaluate_rejects_a_malformed_parameter_block(client, overrides):
    payload = {
        "judge_provider": "local",
        "judge": "j",
        "candidate_provider": "local",
        "candidates": ["m"],
        "test_cases": [{"question": "Q"}],
    }
    payload.update(overrides)

    response = client.post("/api/evaluate", json=payload)

    assert response.status_code == 400


def test_evaluate_rejects_an_unknown_parameter(client, local):
    payload = _payload(
        candidates=["m"],
        test_cases=[{"question": "Q"}],
        candidate_params={"top_z": 1},
    )

    response = client.post("/api/evaluate", json=payload)

    assert response.status_code == 400
    assert "unknown parameter" in response.get_json()["error"]


def test_the_request_preview_shows_the_judge_parameters_of_the_form(client, local):
    payload = _payload(
        candidates=["m"], test_cases=[{"question": "Q"}], judge_params={"seed": 7}
    )

    body = client.post("/api/preview", json=payload).get_json()

    assert body["body"]["options"]["seed"] == 7


def test_a_run_started_from_a_form_keeps_the_ids_it_was_given(client, services, local):
    services.spawn = MagicMock()
    payload = _payload(
        candidates=["m"],
        test_cases=[{"id": "en-fact", "question": "Q"}, {"question": "R"}],
    )

    with patch.object(OllamaClient, "get_models", return_value=["j", "m"]):
        response = client.post("/api/evaluate", json=payload)

    assert response.get_json()["questions"] == ["en-fact", "q2"]
