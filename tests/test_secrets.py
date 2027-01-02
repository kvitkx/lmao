"""
Unit tests for mounted secrets in LMAO_SECRETS_DIR and SecretStore resolution.
"""

import os
import threading
from unittest.mock import patch

import pytest

from core import fields
from core.project import Provider as ProjectProvider
from core.registry import (
    SECRET_DIR,
    SECRET_ENV,
    SECRET_FILE,
    InvalidProvider,
    Registry,
    SecretStore,
    ResolvePolicy,
    _inline_client,
)
from core.secrets import SECRETS_DIR_ENV, SecretError, read_mounted


def _store(tmp_path, env):
    return SecretStore(str(tmp_path / "secrets.json"), threading.RLock(), env)


def _write(path, content: bytes):
    path.write_bytes(content)
    return path


def test_unset_dir_preserves_env_and_file_including_foo_file(tmp_path):
    store = _store(tmp_path, {"LMAO_SECRET_FOO_FILE": "sk-env-1234"})
    assert store.key("foo_file") == "sk-env-1234"
    assert store.source("foo_file") == SECRET_ENV

    store.set("bar", "sk-json-5678")
    assert store.key("bar") == "sk-json-5678"
    assert store.source("bar") == SECRET_FILE
    assert store.key("missing") is None
    assert store.source("missing") is None


def test_precedence_env_over_dir_over_file(tmp_path):
    sdir = tmp_path / "secrets"
    sdir.mkdir()
    _write(sdir / "LMAO_SECRET_A", b"sk-dir-1111")
    _write(sdir / "LMAO_SECRET_B", b"sk-dir-2222")

    # Seed secrets.json for a, b, and c.
    base = _store(tmp_path, {})
    base.set("a", "sk-json-aaaa")
    base.set("b", "sk-json-bbbb")
    base.set("c", "sk-json-cccc")

    env = {
        SECRETS_DIR_ENV: str(sdir),
        "LMAO_SECRET_A": "sk-env-9999",
    }
    store = _store(tmp_path, env)

    assert store.key("a") == "sk-env-9999"
    assert store.source("a") == SECRET_ENV
    assert store.key("b") == "sk-dir-2222"
    assert store.source("b") == SECRET_DIR
    assert store.key("c") == "sk-json-cccc"
    assert store.source("c") == SECRET_FILE


def test_empty_env_falls_through_to_dir(tmp_path):
    sdir = tmp_path / "secrets"
    sdir.mkdir()
    _write(sdir / "LMAO_SECRET_OPENAI", b"sk-dir-1234\n")

    store = _store(tmp_path, {SECRETS_DIR_ENV: str(sdir), "LMAO_SECRET_OPENAI": "   "})
    assert store.key("openai") == "sk-dir-1234"
    assert store.source("openai") == SECRET_DIR


def test_missing_dir_and_unreadable_file_fail_closed(tmp_path):
    base = _store(tmp_path, {})
    base.set("openai", "sk-json-fallback")

    missing_env = {SECRETS_DIR_ENV: str(tmp_path / "does-not-exist")}
    store = _store(tmp_path, missing_env)
    with pytest.raises(SecretError):
        store.key("openai")
    with pytest.raises(SecretError):
        store.source("openai")

    sdir = tmp_path / "secrets"
    sdir.mkdir()
    _write(sdir / "LMAO_SECRET_OPENAI", b"sk-dir-secret")
    dir_store = _store(tmp_path, {SECRETS_DIR_ENV: str(sdir)})
    with patch("builtins.open", side_effect=PermissionError("denied")):
        with pytest.raises(SecretError) as exc:
            dir_store.key("openai")
    assert "sk-dir-secret" not in str(exc.value)


def test_absent_file_in_valid_dir_falls_through(tmp_path):
    sdir = tmp_path / "secrets"
    sdir.mkdir()
    base = _store(tmp_path, {})
    base.set("openai", "sk-json-fallback")

    store = _store(tmp_path, {SECRETS_DIR_ENV: str(sdir)})
    assert store.key("openai") == "sk-json-fallback"
    assert store.source("openai") == SECRET_FILE


@pytest.mark.parametrize(
    "raw,expected",
    [
        (b"sk-plain-1234", "sk-plain-1234"),
        (b"sk-lf-1234\n", "sk-lf-1234"),
        (b"sk-crlf-1234\r\n", "sk-crlf-1234"),
    ],
)
def test_read_mounted_valid_endings(tmp_path, raw, expected):
    sdir = tmp_path / "secrets"
    sdir.mkdir()
    _write(sdir / "LMAO_SECRET_OPENAI", raw)
    assert read_mounted("LMAO_SECRET_OPENAI", {SECRETS_DIR_ENV: str(sdir)}) == expected


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"\n",
        b"sk-embedded\nnewline",
        b"sk-with space",
        b"sk-non-ascii-\xc3\xa9",
        b"a" * (fields.MAX_KEY_LENGTH + 1),
        b"a" * (fields.MAX_KEY_LENGTH + 3),
    ],
)
def test_read_mounted_rejects_bad_content_without_leaking(tmp_path, raw):
    sdir = tmp_path / "secrets"
    sdir.mkdir()
    _write(sdir / "LMAO_SECRET_OPENAI", raw)
    with pytest.raises(SecretError) as exc:
        read_mounted("LMAO_SECRET_OPENAI", {SECRETS_DIR_ENV: str(sdir)})
    if raw:
        assert raw.decode("latin-1") not in str(exc.value)


def test_read_mounted_rejects_invalid_name_and_allows_symlink(tmp_path):
    sdir = tmp_path / "secrets"
    sdir.mkdir()
    env = {SECRETS_DIR_ENV: str(sdir)}

    with pytest.raises(SecretError):
        read_mounted("LMAO_SECRET_../ETC", env)
    with pytest.raises(SecretError):
        read_mounted("OPENAI_API_KEY", env)

    target = tmp_path / "data"
    target.mkdir()
    _write(target / "token", b"sk-symlink-1234\n")
    os.symlink(target / "token", sdir / "LMAO_SECRET_OPENAI")

    assert read_mounted("LMAO_SECRET_OPENAI", env) == "sk-symlink-1234"


def test_rotation_applies_to_new_client_only(tmp_path):
    sdir = tmp_path / "secrets"
    sdir.mkdir()
    secret_file = sdir / "LMAO_SECRET_MYAPI"
    _write(secret_file, b"sk-old-1111")

    reg = Registry(str(tmp_path), env={SECRETS_DIR_ENV: str(sdir)})
    reg.add("myapi", "openai_compat", "https://api.example.com/v1")
    reg.confirm("myapi")

    old_client = reg.client("myapi")
    assert old_client.api_key == "sk-old-1111"

    _write(secret_file, b"sk-new-2222")
    new_client = reg.client("myapi")
    assert new_client.api_key == "sk-new-2222"
    assert old_client.api_key == "sk-old-1111"


def test_set_blocked_when_shadowed_by_dir_and_delete_cleans_json(tmp_path):
    sdir = tmp_path / "secrets"
    sdir.mkdir()
    base = _store(tmp_path, {})
    base.set("openai", "sk-json-old")

    _write(sdir / "LMAO_SECRET_OPENAI", b"sk-dir-live")
    store = _store(tmp_path, {SECRETS_DIR_ENV: str(sdir)})

    with pytest.raises(InvalidProvider) as exc:
        store.set("openai", "sk-new-value")
    assert exc.value.code == "key_from_secrets_dir"

    store.delete("openai")
    assert store._file_keys() == {}
    assert store.key("openai") == "sk-dir-live"


def test_project_auth_env_ignores_secrets_dir(tmp_path, monkeypatch):
    sdir = tmp_path / "secrets"
    sdir.mkdir()
    _write(sdir / "LMAO_SECRET_OPENAI", b"sk-dir-should-not-be-used")
    monkeypatch.setenv(SECRETS_DIR_ENV, str(sdir))
    monkeypatch.delenv("LMAO_SECRET_OPENAI", raising=False)

    provider = ProjectProvider(
        id="openai",
        kind="openai_compat",
        base_url="https://api.example.com/v1",
        auth_env="LMAO_SECRET_OPENAI",
    )
    client = _inline_client(provider, [], ResolvePolicy(allow_cloud=True))
    assert client.api_key == ""
