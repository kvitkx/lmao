"""
Unit tests for reading and writing the JSON files of the server.
"""

import os
import stat

import pytest

from core.jsonfile import read_json, write_json, write_private_json


def test_a_written_object_is_read_back(tmp_path):
    path = str(tmp_path / "a.json")

    write_json(path, {"title": "я"})

    assert read_json(path) == {"title": "я"}
    assert "я" in open(path, encoding="utf-8").read()


def test_write_leaves_no_temporary_file(tmp_path):
    write_json(str(tmp_path / "a.json"), {})

    assert [p.name for p in tmp_path.iterdir()] == ["a.json"]


def test_a_missing_file_reads_as_none(tmp_path):
    assert read_json(str(tmp_path / "missing.json")) is None


@pytest.mark.parametrize("content", ["", "{not json", "[]", "5", "null"])
def test_a_damaged_file_or_a_non_object_reads_as_none(tmp_path, content):
    path = tmp_path / "a.json"
    path.write_text(content, encoding="utf-8")

    assert read_json(str(path)) is None


def test_a_private_file_is_for_the_owner_only_even_over_an_open_one(tmp_path):
    path = tmp_path / "a.json"
    path.write_text("{}", encoding="utf-8")
    os.chmod(path, 0o644)

    write_private_json(str(path), {"title": "я"})

    assert read_json(str(path)) == {"title": "я"}
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert [p.name for p in tmp_path.iterdir()] == ["a.json"]


def test_a_private_file_creates_its_directory_for_the_owner_only(tmp_path):
    path = tmp_path / "new" / "a.json"

    write_private_json(str(path), {})

    assert stat.S_IMODE(os.stat(path.parent).st_mode) == 0o700
