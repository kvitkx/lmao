"""
Unit tests for the parameters of a run, question ids and the project file in the UI.
"""

import json
from unittest.mock import MagicMock, patch

import pytest

from core.project import (
    Execution,
    ProjectError,
    build_project,
    form_of,
    parse_project,
    to_text,
)

HEADER = {"type": "lmao", "format": 1}
PROVIDER = {"type": "provider", "id": "local", "kind": "ollama"}
JUDGE = {"type": "judge", "provider": "local", "model": "j"}
CANDIDATE = {"type": "candidate", "id": "c1", "provider": "local", "model": "m"}
QUESTION = {"type": "question", "id": "q1", "question": "Q?"}


def _payload(**overrides):
    payload = {
        "judge": "j",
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


def _text(*records):
    return "\n".join(json.dumps(r) for r in records) + "\n"


def _ids(project):
    return [q.id for q in project.questions]


# --- question ids -----------------------------------------------------------


def test_questions_without_an_id_are_numbered():
    assert _ids(build_project(_payload())) == ["q1", "q2"]


def test_an_explicit_id_is_kept_and_the_numbering_goes_around_it():
    cases = [
        {"id": "q2", "question": "A"},
        {"question": "B"},
        {"id": "astronomy", "question": "C"},
        {"question": "D"},
    ]

    project = build_project(_payload(test_cases=cases))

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
        build_project(_payload(test_cases=cases))


# --- parameters of a run ----------------------------------------------------


def test_changed_parameters_go_on_top_of_the_defaults():
    project = build_project(
        _payload(candidate_params={"temperature": 0.2}, judge_params={"seed": 7})
    )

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
        build_project(_payload(**overrides))


def test_scoring_and_execution_of_the_form_win_over_the_server_limits():
    project = build_project(
        _payload(
            scoring={"pass_min_score": 80}, execution={"retries": 1, "workers": 8}
        ),
        execution=Execution(workers=2, timeout_s=300),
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
    project = build_project(payload)

    form = form_of(project)

    assert form["judge_provider"] == "ollama"
    assert form["candidates"] == ["m", "n"]
    assert form["candidate_params"] == {"temperature": 0.2}
    assert form["judge_params"] == {"seed": 1}
    assert form["scoring"] == {"pass_min_score": 80}
    assert form["execution"] == {"retries": 1}
    assert [c["id"] for c in form["test_cases"]] == ["en-fact", "q2"]
    assert [c["tag"] for c in form["test_cases"]] == ["astronomy", ""]
    assert build_project(form) == project
    assert parse_project(to_text(project)) == project


def test_the_form_of_an_openai_judge_round_trips():
    url = "https://api.example.com/v1"
    project = build_project(_payload(judge_provider="openai"), openai_url=url)

    form = form_of(project)

    assert form["judge_provider"] == "openai"
    assert build_project(form, openai_url=url) == project


def test_the_workers_and_timeout_of_a_file_are_noted_not_taken():
    text = _text(
        HEADER,
        PROVIDER,
        JUDGE,
        CANDIDATE,
        QUESTION,
        {"type": "execution", "workers": 4, "timeout_s": 60, "retries": 1},
    )

    form = form_of(parse_project(text))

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
            "supports only candidates on Ollama",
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
        form_of(project)


# --- the endpoints ----------------------------------------------------------


def test_export_returns_the_text_of_the_project(client):
    response = client.post("/api/project/export", json=_payload())

    assert response.status_code == 200
    body = response.get_json()
    assert body["filename"] == "lmao-project.jsonl"
    assert parse_project(body["text"]) == build_project(_payload())
    assert "base_url" not in body["text"]


def test_export_needs_a_valid_form(client):
    assert client.post("/api/project/export", json={}).status_code == 400
    bad = client.post("/api/project/export", json=_payload(candidates=[]))
    assert bad.status_code == 400


def test_export_of_an_openai_judge_needs_the_saved_connection(client):
    response = client.post(
        "/api/project/export", json=_payload(judge_provider="openai")
    )

    assert response.status_code == 400
    assert "base URL" in response.get_json()["error"]


def test_import_returns_the_form(client):
    text = to_text(build_project(_payload()))

    response = client.post("/api/project/import", json={"text": text})

    assert response.status_code == 200
    form = response.get_json()
    assert form["candidates"] == ["m", "n"]
    assert form["base_rationale"] == "Be strict."
    assert form["notes"] == []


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


def test_import_of_an_openai_judge_notes_the_connection(client, services):
    project = build_project(
        _payload(judge_provider="openai"), openai_url="https://api.example.com/v1"
    )
    body = {"text": to_text(project)}

    missing = client.post("/api/project/import", json=body).get_json()["notes"]
    services.connection_store.save("https://api.example.com/v1", "sk-secret-1234")
    same = client.post("/api/project/import", json=body).get_json()["notes"]
    services.connection_store.save("https://other.example.com/v1", "sk-secret-1234")
    other = client.post("/api/project/import", json=body).get_json()["notes"]

    assert missing == [
        "the judge is an OpenAI-compatible API at api.example.com: "
        "add the connection (a project file never holds the key)"
    ]
    assert same == []
    assert other == [
        "the judge of the file is at api.example.com, "
        "the saved connection is at other.example.com: "
        "the run uses the saved connection"
    ]


@pytest.mark.parametrize(
    "overrides",
    [
        {"candidate_params": []},
        {"scoring": 5},
        {"test_cases": [{"question": "Q", "id": 5}]},
    ],
)
def test_evaluate_rejects_a_malformed_parameter_block(client, overrides):
    payload = {"judge": "j", "candidates": ["m"], "test_cases": [{"question": "Q"}]}
    payload.update(overrides)

    response = client.post("/api/evaluate", json=payload)

    assert response.status_code == 400


def test_evaluate_rejects_an_unknown_parameter(client):
    payload = {
        "judge": "j",
        "candidates": ["m"],
        "test_cases": [{"question": "Q"}],
        "candidate_params": {"top_z": 1},
    }

    response = client.post("/api/evaluate", json=payload)

    assert response.status_code == 400
    assert "unknown parameter" in response.get_json()["error"]


def test_the_request_preview_shows_the_judge_parameters_of_the_form(client):
    payload = {
        "judge": "j",
        "candidates": ["m"],
        "test_cases": [{"question": "Q"}],
        "judge_params": {"seed": 7},
    }

    body = client.post("/api/preview", json=payload).get_json()

    assert body["body"]["options"]["seed"] == 7


def test_a_run_started_from_a_form_keeps_the_ids_it_was_given(client, services):
    services.spawn = MagicMock()
    payload = {
        "judge": "j",
        "candidates": ["m"],
        "test_cases": [{"id": "en-fact", "question": "Q"}, {"question": "R"}],
    }

    with patch.object(services.ollama, "get_models", return_value=["j", "m"]):
        response = client.post("/api/evaluate", json=payload)

    assert response.get_json()["questions"] == ["en-fact", "q2"]
