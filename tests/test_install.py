"""Smoke tests for the interactive installers."""

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
INSTALL_SH = ROOT / "scripts" / "install.sh"
INSTALL_PS1 = ROOT / "scripts" / "install.ps1"


def _run_sh(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(INSTALL_SH), *args],
        input="",
        text=True,
        capture_output=True,
        check=False,
    )


def test_install_sh_help():
    result = _run_sh("--help")
    assert result.returncode == 0
    assert "--mode" in result.stdout
    assert "--registry" in result.stdout
    assert "--dry-run" in result.stdout


def test_install_sh_rejects_invalid_mode():
    result = _run_sh("--mode", "invalid", "--yes")
    assert result.returncode != 0
    assert "Invalid --mode" in result.stderr


def test_install_sh_dry_run_prebuilt_dockerhub_default():
    result = _run_sh("--mode", "prebuilt", "--surface", "web", "--dry-run", "--yes")
    assert result.returncode == 0
    assert "docker pull docker.io/kvitkx/lmao:latest" in result.stdout
    assert "lmao_data:/app/data" in result.stdout
    assert "127.0.0.1:2866:5000" in result.stdout


def test_install_sh_dry_run_prebuilt_dockerhub_cli():
    result = _run_sh(
        "--mode",
        "prebuilt",
        "--registry",
        "dockerhub",
        "--surface",
        "cli",
        "--dry-run",
        "--yes",
    )
    assert result.returncode == 0
    assert "docker pull docker.io/kvitkx/lmao:latest" in result.stdout
    assert "python cli.py --help" in result.stdout


def test_install_sh_dry_run_compose_ollama_passes_runtime_to_pull():
    result = _run_sh(
        "--mode",
        "compose",
        "--runtime",
        "ollama",
        "--gpu",
        "1",
        "--pull-model",
        "gemma3:1b",
        "--surface",
        "web",
        "--dry-run",
        "--yes",
    )
    assert result.returncode == 0
    assert "pull ENV=prod RUNTIME=ollama GPU=1 MODEL=gemma3:1b" in result.stdout


def test_install_sh_dry_run_local_uv_pins_tag_and_no_dev():
    result = _run_sh(
        "--mode",
        "local",
        "--dir",
        "relative-lmao-dir",
        "--surface",
        "web",
        "--dry-run",
        "--yes",
    )
    assert result.returncode == 0
    assert "lmao-assets-<latest-tag>.tar.gz" in result.stdout
    assert "uv sync --locked --no-dev --project" in result.stdout
    assert "--port 2866" in result.stdout


def test_install_sh_hardening_guards():
    text = INSTALL_SH.read_text(encoding="utf-8")
    assert '${host_flag[@]+"${host_flag[@]}"}' in text
    assert 'main "$@"' in text
    assert "{ : </dev/tty; } 2>/dev/null" in text


def test_install_ps1_covers_modes_and_hardening():
    text = INSTALL_PS1.read_text(encoding="utf-8")
    for token in (
        "ghcr.io/kvitkx/lmao:latest",
        "docker.io/kvitkx/lmao:latest",
        "lmao-assets-",
        "Get-FileHash",
        "$DryRun",
        "Test-Native",
        "System32\\tar.exe",
        '"volume", "create", "ollama"',
        "Tls12",
    ):
        assert token in text


@pytest.mark.skipif(not shutil.which("pwsh"), reason="pwsh not installed")
def test_install_ps1_dry_run_prebuilt():
    result = subprocess.run(
        [
            "pwsh",
            "-NoProfile",
            "-File",
            str(INSTALL_PS1),
            "-Mode",
            "prebuilt",
            "-Surface",
            "web",
            "-DryRun",
            "-Yes",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "docker pull docker.io/kvitkx/lmao:latest" in result.stdout
