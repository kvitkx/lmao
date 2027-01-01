"""
Unit tests for the project file: parsing, writing, hashes and the builder.
"""

import json
import re
from dataclasses import replace

import pytest
from payloads import judged

from core.form import build_project, partial_form_of
from core.project import (
    FORMAT,
    ProjectError,
    Provider,
    answer_input_sha256,
    definition_sha256,
    grading_profile_sha256,
    layer_hashes,
    parse_project,
    parse_project_partial,
    resolved_params,
    to_records,
    to_text,
)
from core.scoring import thresholds
from core.settings import SCOPE_CANDIDATE, SCOPE_JUDGE, default_of

JUDGE_NUM_CTX = default_of(SCOPE_JUDGE, "context_length")
JUDGE_NUM_PREDICT = default_of(SCOPE_JUDGE, "max_output_tokens")
JUDGE_SEED = default_of(SCOPE_JUDGE, "seed")
CANDIDATE_MAX_OUTPUT_TOKENS = default_of(SCOPE_CANDIDATE, "max_output_tokens")

PROVIDERS = {
    "local": Provider("local", "ollama", "http://localhost:11434"),
    "remote": Provider("remote", "openai_compat", "https://api.example.com/v1"),
}

HEADER = {"type": "lmao", "format": FORMAT}
PROVIDER = {"type": "provider", "id": "local", "kind": "ollama"}
JUDGE = {"type": "judge", "provider": "local", "model": "j:1b"}
CANDIDATE = {"type": "candidate", "id": "c1", "provider": "local", "model": "m:1b"}
QUESTION = {"type": "question", "id": "q1", "question": "What is 2+2?"}
BASE = (HEADER, PROVIDER, JUDGE, CANDIDATE, QUESTION)


def _text(*records):
    lines = (r if isinstance(r, str) else json.dumps(r) for r in records)
    return "\n".join(lines) + "\n"


def _project(*extra):
    return _text(*BASE, *extra)


def _error(text):
    with pytest.raises(ProjectError) as error:
        parse_project(text)
    return error.value


FULL = _text(
    {**HEADER, "title": "SQL shortlist"},
    {
        "type": "provider",
        "id": "local",
        "kind": "ollama",
        "base_url": "http://127.0.0.1:11434",
    },
    {
        "type": "provider",
        "id": "or",
        "kind": "openai_compat",
        "base_url": "https://openrouter.ai/api/v1",
        "auth": {"env": "LMAO_SECRET_OPENROUTER"},
    },
    {
        "type": "params",
        "temperature": 0,
        "seed": 42,
        "max_output_tokens": 2048,
        "context_length": 8192,
    },
    {
        "type": "judge",
        "id": "j1",
        "provider": "or",
        "model": "openai/gpt-4.1",
        "params": {"temperature": 0},
    },
    {
        "type": "candidate",
        "id": "qwen",
        "provider": "local",
        "model": "qwen3:8b",
        "label": "Qwen 8B",
        "params": {"context_length": 16384},
        "backend_options": {"ollama": {"num_batch": 512}},
    },
    {"type": "criteria", "text": "Correctness first."},
    {
        "type": "scoring",
        "pass_min_score": 80,
        "critical_below": 30,
        "pass_rate": 0.5,
        "min_questions": 3,
    },
    {
        "type": "question",
        "id": "q1",
        "tag": "sql",
        "question": "Q?",
        "specific_rationale": "R",
        "reference": "A",
    },
    {"type": "question", "id": "q2", "question": "Q2"},
    {"type": "execution", "workers": 4, "timeout_s": 300, "retries": 2},
)


# --- parsing ----------------------------------------------------------------


def test_a_minimal_project_gets_its_defaults():
    project = parse_project(_project())

    assert project.title == ""
    assert [(p.id, p.kind, p.base_url, p.auth_env) for p in project.providers] == [
        ("local", "ollama", None, None)
    ]
    assert (
        project.judges[0].id,
        project.judges[0].provider,
        project.judges[0].model,
    ) == (
        "judge",
        "local",
        "j:1b",
    )
    [candidate] = project.candidates
    assert (candidate.id, candidate.label) == ("c1", "m:1b")
    assert (candidate.params, candidate.backend_options) == ({}, {})
    [question] = project.questions
    assert (question.id, question.tag, question.reference) == ("q1", "", None)
    assert question.specific_rationale == ""
    assert (project.params, project.criteria) == ({}, "")
    assert project.scoring.as_dict() == thresholds()
    assert project.execution == replace(project.execution, workers=None)
    assert project.execution.timeout_s is None


def test_every_record_type_is_read():
    project = parse_project(FULL)

    assert project.title == "SQL shortlist"
    assert [p.id for p in project.providers] == ["local", "or"]
    assert project.providers[1].auth_env == "LMAO_SECRET_OPENROUTER"
    assert project.params == {
        "temperature": 0,
        "seed": 42,
        "max_output_tokens": 2048,
        "context_length": 8192,
    }
    assert project.judges[0].id == "j1"
    assert resolved_params(project, project.judges[0]) == project.params
    [candidate] = project.candidates
    assert candidate.label == "Qwen 8B"
    assert candidate.backend_options == {"ollama": {"num_batch": 512}}
    assert resolved_params(project, candidate)["context_length"] == 16384
    assert project.criteria == "Correctness first."
    assert project.scoring.as_dict() == {
        "pass_min_score": 80,
        "critical_below": 30,
        "pass_rate": 0.5,
        "min_questions": 3,
    }
    first, second = project.questions
    assert (first.tag, first.specific_rationale, first.reference) == ("sql", "R", "A")
    assert (second.tag, second.reference) == ("", None)
    assert (project.execution.workers, project.execution.timeout_s) == (4, 300)
    assert project.execution.retries == 2


def test_a_project_round_trips_through_text():
    project = parse_project(FULL)

    again = parse_project(to_text(project))

    assert again == project
    assert to_text(again) == to_text(project)


def test_unset_optional_records_are_not_written():
    records = to_records(parse_project(_project()))

    assert [r["type"] for r in records] == [
        "lmao",
        "provider",
        "judge",
        "candidate",
        "scoring",
        "question",
    ]


def test_blank_lines_a_bom_windows_line_ends_and_x_fields_are_tolerated():
    text = _text(
        {**HEADER, "x-origin": "generator"},
        "",
        PROVIDER,
        JUDGE,
        CANDIDATE,
        {**QUESTION, "x-note": "hi"},
        {"type": "params", "x-hint": 1},
    )

    project = parse_project("\ufeff" + text.replace("\n", "\r\n"))

    assert project.questions[0].id == "q1"
    assert project.params == {}


def test_records_may_come_in_any_order_and_point_forward():
    text = _text(HEADER, QUESTION, CANDIDATE, JUDGE, PROVIDER)

    assert parse_project(text).judges[0].provider == "local"


@pytest.mark.parametrize(
    "extra, fragment",
    [
        ({"type": "mystery"}, "unknown record type"),
        ({**HEADER}, "header can only be the first"),
        ({"type": "judge", "provider": "local", "model": "x"}, "duplicate judge id"),
        ({"type": "criteria", "text": "a"}, None),
        (
            {"type": "provider", "id": "local", "kind": "ollama"},
            "duplicate provider id",
        ),
        (
            {"type": "candidate", "id": "c1", "provider": "local", "model": "x"},
            "duplicate candidate id",
        ),
        (
            {"type": "candidate", "id": "c2", "provider": "nope", "model": "x"},
            "unknown provider 'nope'",
        ),
        ({"type": "candidate", "id": "c2", "provider": "local"}, "needs 'model'"),
        (
            {
                "type": "candidate",
                "id": "c2",
                "provider": "local",
                "model": "x",
                "params": {"top_p": 2},
            },
            "'top_p'",
        ),
        (
            {
                "type": "candidate",
                "id": "c2",
                "provider": "local",
                "model": "x",
                "backend_options": {"ollama": 1},
            },
            "'backend_options'",
        ),
        ({"type": "question", "id": "q1", "question": "x"}, "duplicate question id"),
        ({"type": "question", "id": "Q 2", "question": "x"}, "'id' must be an id"),
        (
            {"type": "question", "id": "q2", "question": "x", "oops": 1},
            "unknown field 'oops'",
        ),
        ({"type": "question", "id": "q2", "question": "  "}, "must not be empty"),
        ({"type": "provider", "id": "p2", "kind": "nope"}, "unknown provider kind"),
        (
            {"type": "provider", "id": "p2", "kind": "openai_compat"},
            "needs 'base_url'",
        ),
        (
            {
                "type": "provider",
                "id": "p2",
                "kind": "ollama",
                "base_url": "http://u:p@h:1",
            },
            "credentials",
        ),
        (
            {
                "type": "provider",
                "id": "p2",
                "kind": "openai_compat",
                "base_url": "https://x/v1",
                "auth": {"env": "AWS_SECRET_ACCESS_KEY"},
            },
            "LMAO_SECRET_",
        ),
        (
            {
                "type": "provider",
                "id": "p2",
                "kind": "openai_compat",
                "base_url": "https://x/v1",
                "auth": {"env": "LMAO_SECRET_X", "token": "t"},
            },
            "'auth' must be",
        ),
        ({"type": "params", "top_z": 1}, "unknown field 'top_z'"),
        ({"type": "params", "temperature": -1}, "'temperature'"),
        ({"type": "params", "seed": True}, "'seed' must be an integer"),
        (
            {"type": "scoring", "pass_min_score": 50, "critical_below": 60},
            "'critical_below'",
        ),
        ({"type": "scoring", "pass_rate": 2}, "'pass_rate'"),
        ({"type": "execution", "workers": 0}, "'workers'"),
    ],
)
def test_a_bad_record_is_named_with_its_line(extra, fragment):
    if fragment is None:  # a valid extra record: the file still parses
        parse_project(_project(extra))
        return

    error = _error(_project(extra))

    assert fragment in error.message
    assert error.line == 6
    assert str(error).startswith("line 6: ")


@pytest.mark.parametrize(
    "text, fragment, line",
    [
        ("", "the file is empty", None),
        ("\n  \n", "the file is empty", None),
        (_text(PROVIDER), "first record must be the header", 1),
        (_text({**HEADER, "format": 1}), "unsupported format", 1),
        (_text({**HEADER, "format": True}), "unsupported format", 1),
        (_text({"type": "lmao"}), "needs 'format'", 1),
        (_text(HEADER, "not json"), "invalid JSON", 2),
        (_text(HEADER, '{"type": "x", "type": "y"}'), "duplicate key 'type'", 2),
        (_text(HEADER, '{"type": "params", "seed": NaN}'), "NaN is not allowed", 2),
        (_text(HEADER, "[1]"), "JSON object", 2),
        (_text(HEADER, {"id": "x"}), "JSON object", 2),
        (_text(HEADER, PROVIDER, JUDGE, QUESTION), "no candidate record", None),
        (_text(HEADER, PROVIDER, JUDGE, CANDIDATE), "no question record", None),
        (
            _text(HEADER, PROVIDER, {**JUDGE, "provider": "nope"}, CANDIDATE, QUESTION),
            "unknown provider 'nope'",
            3,
        ),
    ],
)
def test_a_broken_file_is_refused_with_the_reason(text, fragment, line):
    error = _error(text)

    assert fragment in error.message
    assert error.line == line


def test_the_number_of_questions_and_candidates_is_limited(monkeypatch):
    monkeypatch.setattr("core.project.MAX_QUESTIONS", 1)
    monkeypatch.setattr("core.project.MAX_CANDIDATES", 1)

    questions = _error(_project({**QUESTION, "id": "q2"}))
    candidates = _error(_project({**CANDIDATE, "id": "c2", "label": "m:1b at 16k"}))

    assert "too many candidates" in candidates.message
    assert "too many questions" in questions.message


def test_a_large_project_parses():
    candidates = [{**CANDIDATE, "id": f"c{i}", "model": f"m{i}"} for i in range(100)]
    questions = [{**QUESTION, "id": f"q{i}"} for i in range(1000)]

    project = parse_project(_text(HEADER, PROVIDER, JUDGE, *candidates, *questions))

    assert (len(project.candidates), len(project.questions)) == (100, 1000)


# --- hashes -----------------------------------------------------------------


def _changed(before, after):
    return {name for name in before if before[name] != after[name]}


def _task(project):
    return answer_input_sha256(project, project.candidates[0], project.questions[0])


def test_the_hashes_are_sha256_hex():
    project = parse_project(_project())

    assert re.fullmatch(r"[0-9a-f]{64}", definition_sha256(project))
    assert set(layer_hashes(project)) == {"answers", "grading", "scoring"}


def test_the_definition_hash_ignores_names_urls_and_execution():
    base = parse_project(_project())
    moved = parse_project(
        _text(
            {**HEADER, "title": "Another title"},
            {
                "type": "provider",
                "id": "box",
                "kind": "ollama",
                "base_url": "http://10.0.0.5:11434",
            },
            {**JUDGE, "provider": "box"},
            {**CANDIDATE, "provider": "box", "label": "Nice name"},
            {**QUESTION, "tag": "t"},
            {"type": "execution", "workers": 8},
        )
    )

    assert definition_sha256(base) == definition_sha256(moved)


def test_the_definition_hash_ignores_order_and_spelled_out_defaults():
    two = [QUESTION, {**QUESTION, "id": "q2", "question": "Other?"}]
    forward = parse_project(_text(HEADER, PROVIDER, JUDGE, CANDIDATE, *two))
    backward = parse_project(_text(HEADER, PROVIDER, JUDGE, CANDIDATE, *two[::-1]))
    explicit = parse_project(_project({"type": "scoring", **thresholds()}))

    assert definition_sha256(forward) == definition_sha256(backward)
    assert definition_sha256(parse_project(_project())) == definition_sha256(explicit)


@pytest.mark.parametrize(
    "records, expected",
    [
        ((HEADER, PROVIDER, JUDGE, CANDIDATE, QUESTION), set()),
        (
            (
                HEADER,
                PROVIDER,
                JUDGE,
                CANDIDATE,
                QUESTION,
                {"type": "criteria", "text": "x"},
            ),
            {"grading"},
        ),
        (
            (HEADER, PROVIDER, {**JUDGE, "model": "other"}, CANDIDATE, QUESTION),
            {"grading"},
        ),
        (
            (
                HEADER,
                PROVIDER,
                JUDGE,
                CANDIDATE,
                {**QUESTION, "specific_rationale": "Must say 4."},
            ),
            {"grading"},
        ),
        (
            (HEADER, PROVIDER, JUDGE, CANDIDATE, {**QUESTION, "question": "Other?"}),
            {"answers", "grading"},
        ),
        (
            (
                HEADER,
                PROVIDER,
                JUDGE,
                {**CANDIDATE, "params": {"temperature": 0.2}},
                QUESTION,
            ),
            {"answers"},
        ),
        (
            (HEADER, PROVIDER, JUDGE, {**CANDIDATE, "id": "renamed"}, QUESTION),
            {"answers"},
        ),
        (
            (
                HEADER,
                PROVIDER,
                JUDGE,
                CANDIDATE,
                QUESTION,
                {"type": "scoring", "pass_min_score": 80},
            ),
            {"scoring"},
        ),
    ],
)
def test_each_layer_hash_follows_its_own_inputs(records, expected):
    base = layer_hashes(parse_project(_project()))

    other = layer_hashes(parse_project(_text(*records)))

    assert _changed(base, other) == expected


def test_the_grading_profile_follows_the_judge_and_the_criteria():
    base = parse_project(_project())
    seed = parse_project(
        _text(HEADER, PROVIDER, {**JUDGE, "params": {"seed": 1}}, CANDIDATE, QUESTION)
    )
    criteria = parse_project(_project({"type": "criteria", "text": "Be strict."}))
    candidate = parse_project(
        _text(HEADER, PROVIDER, JUDGE, {**CANDIDATE, "model": "z"}, QUESTION)
    )

    assert (
        len({grading_profile_sha256(p, p.judges[0]) for p in (base, seed, criteria)})
        == 3
    )
    assert grading_profile_sha256(
        candidate, candidate.judges[0]
    ) == grading_profile_sha256(base, base.judges[0])


def test_an_answer_task_is_identified_by_what_it_asks_not_by_names():
    base = parse_project(_project())

    def variant(candidate=None, question=None, provider=None):
        return parse_project(
            _text(
                HEADER,
                PROVIDER,
                {"type": "provider", "id": "cloud", "kind": "llama_cpp"},
                JUDGE,
                {**CANDIDATE, **(candidate or {})},
                {**QUESTION, **(question or {})},
            )
        )

    assert _task(variant({"id": "other", "label": "Other"}, {"tag": "t"})) == _task(
        base
    )
    assert _task(variant({"model": "z"})) != _task(base)
    assert _task(variant({"params": {"seed": 1}})) != _task(base)
    assert _task(variant({"backend_options": {"ollama": {"a": 1}}})) != _task(base)
    assert _task(variant({"provider": "cloud"})) != _task(base)
    assert _task(variant(question={"question": "Other?"})) != _task(base)


def test_a_default_and_an_own_parameter_with_the_same_value_hash_alike():
    defaults = parse_project(_project({"type": "params", "temperature": 0}))
    own = parse_project(
        _text(
            HEADER,
            PROVIDER,
            JUDGE,
            {**CANDIDATE, "params": {"temperature": 0.0}},
            QUESTION,
        )
    )

    assert _task(defaults) == _task(own)


def test_own_parameters_win_over_the_defaults():
    project = parse_project(
        _text(
            HEADER,
            PROVIDER,
            {"type": "params", "temperature": 0, "seed": 1},
            JUDGE,
            {**CANDIDATE, "params": {"seed": 2}},
            QUESTION,
        )
    )

    assert resolved_params(project, project.candidates[0]) == {
        "temperature": 0,
        "seed": 2,
    }


# --- from the web UI --------------------------------------------------------


def _payload(**overrides):
    payload = {
        "judge_provider": "local",
        "judge": "j",
        "candidate_provider": "local",
        "candidates": ["m", "m", "n"],
        "base_rationale": " Be strict. ",
        "test_cases": [
            {
                "tag": "logic",
                "question": " Q1 ",
                "specific_rationale": "Must say 4.",
                "reference": " Four. ",
            },
            {"question": "Q2"},
        ],
    }
    payload.update(overrides)
    return judged(payload)


def test_a_payload_becomes_a_project_with_the_parameters_of_today():
    project = build_project(_payload(), PROVIDERS)

    assert [(p.id, p.kind, p.base_url) for p in project.providers] == [
        ("local", "ollama", "http://localhost:11434")
    ]
    assert (
        project.judges[0].id,
        project.judges[0].provider,
        project.judges[0].model,
    ) == (
        "judge",
        "local",
        "j",
    )
    assert project.judges[0].params == {
        "temperature": 0,
        "seed": JUDGE_SEED,
        "context_length": JUDGE_NUM_CTX,
        "max_output_tokens": JUDGE_NUM_PREDICT,
        "think": False,
    }
    expected = {"max_output_tokens": CANDIDATE_MAX_OUTPUT_TOKENS, "think": False}
    assert [
        (c.id, c.provider, c.model, c.label, c.params) for c in project.candidates
    ] == [
        ("c1", "local", "m", "m", expected),
        ("c2", "local", "n", "n", expected),
    ]
    assert project.criteria == "Be strict."
    assert [
        (q.id, q.tag, q.question, q.specific_rationale, q.reference)
        for q in project.questions
    ] == [
        ("q1", "logic", "Q1", "Must say 4.", "Four."),
        ("q2", "Q2", "Q2", "", None),
    ]
    assert parse_project(to_text(project)) == project


def test_the_judge_may_live_on_another_provider_than_the_candidates():
    project = build_project(_payload(judge_provider="remote"), PROVIDERS)

    assert project.judges[0].provider == "remote"
    assert project.provider("remote").kind == "openai_compat"
    assert project.provider("remote").base_url == "https://api.example.com/v1"
    assert [p.id for p in project.providers] == ["local", "remote"]
    assert {c.provider for c in project.candidates} == {"local"}
    assert parse_project(to_text(project)) == project


def test_a_judge_on_the_provider_of_the_candidates_adds_no_second_provider():
    project = build_project(_payload(), PROVIDERS)

    assert [p.id for p in project.providers] == ["local"]


def test_a_provider_without_an_address_still_makes_a_project():
    project = build_project(_payload(), {"local": Provider("local", "ollama")})

    assert project.providers[0].base_url is None
    assert parse_project(to_text(project)) == project


@pytest.mark.parametrize(
    "overrides",
    [{"judge_provider": "nope"}, {"candidate_provider": "nope"}],
)
def test_a_provider_that_is_not_connected_is_refused(overrides):
    with pytest.raises(ProjectError, match="unknown provider 'nope'"):
        build_project(_payload(**overrides), PROVIDERS)


# --- labels -----------------------------------------------------------------


def test_two_candidates_may_not_share_a_label():
    error = _error(_project({**CANDIDATE, "id": "c2"}))

    assert "duplicate candidate label" in error.message
    assert error.line == 6
    # the same model twice is fine when each has its own label
    parse_project(_project({**CANDIDATE, "id": "c2", "label": "m:1b at 16k"}))


def test_a_payload_with_names_that_differ_by_blanks_has_one_candidate():
    project = build_project(_payload(candidates=["m", " m "]), PROVIDERS)

    assert [c.label for c in project.candidates] == ["m"]


# --- per-candidate overrides ------------------------------------------------

_CONNECTED = {
    "local": Provider("local", "ollama", "http://localhost:11434"),
    "api": Provider("api", "openai_compat", "https://api.example/v1"),
}


def _entries_payload(**changes):
    return judged(
        {
            "judge_provider": "local",
            "judge": "m",
            "candidate_provider": "local",
            "candidates": ["m"],
            "test_cases": [{"question": "Why?"}],
            **changes,
        }
    )


def test_legacy_names_are_deduplicated_and_share_the_parameters():
    project = build_project(
        _entries_payload(candidates=["m", " m ", "n"], candidate_params={"seed": 7}),
        _CONNECTED,
    )

    assert [(c.id, c.label) for c in project.candidates] == [("c1", "m"), ("c2", "n")]
    assert project.candidates[0].params == project.candidates[1].params
    assert project.candidates[0].params["seed"] == 7


def test_one_model_as_judge_and_candidates_keeps_separate_parameters():
    project = build_project(
        _entries_payload(
            judge_params={"temperature": 0},
            candidates=[
                {"model": "m", "params": {"temperature": 0.7}},
                {"model": "m", "id": "c1", "params": {"temperature": 1}},
            ],
        ),
        _CONNECTED,
    )
    first, second = project.candidates

    assert resolved_params(project, project.judges[0])["temperature"] == 0
    assert resolved_params(project, first)["temperature"] == 0.7
    assert resolved_params(project, second)["temperature"] == 1
    assert (first.id, second.id) == ("c2", "c1")
    assert (first.label, second.label) == ("m", "m #2")
    assert parse_project(to_text(project)) == project


def test_a_parameter_change_only_invalidates_its_own_work():
    def build(judge=0, second=0.5):
        entries = [{"model": "m"}, {"model": "m", "params": {"temperature": second}}]
        return build_project(
            _entries_payload(candidates=entries, judge_params={"temperature": judge}),
            _CONNECTED,
        )

    def answers(project):
        question = project.questions[0]
        return [answer_input_sha256(project, c, question) for c in project.candidates]

    base, judged, changed = build(), build(judge=1), build(second=0.9)

    assert answers(judged) == answers(base)
    assert grading_profile_sha256(judged, judged.judges[0]) != grading_profile_sha256(
        base, base.judges[0]
    )
    assert answers(changed)[0] == answers(base)[0]
    assert answers(changed)[1] != answers(base)[1]
    assert grading_profile_sha256(changed, changed.judges[0]) == grading_profile_sha256(
        base, base.judges[0]
    )


def test_overrides_survive_import_form_and_run():
    project = build_project(
        _entries_payload(
            candidate_params={"seed": 7},
            candidates=[
                {"id": "cold", "model": "m", "params": {"temperature": 0.1}},
                {"id": "hot", "model": "m", "label": "hot", "params": {"seed": 1}},
                {"model": "x", "provider": "api"},
            ],
        ),
        _CONNECTED,
    )

    form = partial_form_of(parse_project_partial(to_text(project)), _CONNECTED)

    assert form["candidates"] == ["m", "x"]
    assert form["provider_issues"] == {"local": "bound", "api": "bound"}
    again = {**form, "candidates": form["candidate_entries"]}
    assert build_project(again, _CONNECTED) == project


@pytest.mark.parametrize(
    "entries, fragment",
    [
        ([{"model": "m", "params": {"nope": 1}}], "unknown parameter"),
        ([{"id": "a", "model": "m"}, {"id": "a", "model": "n"}], "duplicate"),
        ([{"label": "a", "model": "m"}, {"label": "a", "model": "n"}], "duplicate"),
        ([{"model": "m", "provider": "gone"}], "unknown provider"),
        ([{"model": "m", "backend_options": {}}], "unknown candidate field"),
    ],
)
def test_a_bad_candidate_entry_is_refused(entries, fragment):
    with pytest.raises(ProjectError, match=fragment):
        build_project(_entries_payload(candidates=entries), _CONNECTED)


def test_the_judging_record_turns_references_and_summary_on():
    record = {"type": "judging", "reference": "judge"}

    project = parse_project(_text(*BASE, record))

    assert (project.reference_judge, project.summary_judge) == ("judge", None)
    assert parse_project(to_text(project)) == project


def test_the_judging_record_must_name_the_judge():
    with pytest.raises(ProjectError, match="unknown judge 'x'"):
        parse_project(_text(*BASE, {"type": "judging", "summary": "x"}))
