"""Checks of the dev setup that nothing else would notice breaking."""

import json
import re
from pathlib import Path

ROOT = Path(__file__).parent.parent


def _compose_dev():
    return (ROOT / "compose.dev.yaml").read_text(encoding="utf-8")


def test_css_watcher_keeps_running_without_a_terminal():
    # Tailwind v4 --watch exits when stdin closes, which it does in a container.
    assert "--watch=always" in _compose_dev()


def test_css_watcher_uses_the_light_stage_and_app_waits_for_it():
    compose = _compose_dev()

    assert "target: css-deps" in compose
    assert "condition: service_healthy" in compose


def test_css_watcher_provides_alpine_and_fonts():
    compose = _compose_dev()

    assert "scripts/build-assets.sh" in compose
    # the healthcheck waits for the files the page needs
    assert "static/vendor/alpine.min.js" in compose
    assert "static/fonts/inter-latin-300.woff2" in compose


def test_alpine_is_pinned_to_an_exact_version():
    package = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))

    assert re.fullmatch(r"\d+\.\d+\.\d+", package["devDependencies"]["alpinejs"])


def _assets_script():
    return (ROOT / "scripts" / "build-assets.sh").read_text(encoding="utf-8")


def test_assets_script_copies_alpine():
    assert "alpinejs/dist/cdn.min.js" in _assets_script()


def test_every_font_file_in_the_css_is_copied_by_the_assets_script():
    css = (ROOT / "static" / "css" / "input.css").read_text(encoding="utf-8")
    script = _assets_script()

    names = re.findall(r'url\("\.\./fonts/([^"]+)"\)', css)

    assert names
    for name in names:
        assert f"fonts/{name}" in script


def test_font_packages_are_pinned_to_exact_versions():
    package = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))
    dev = package["devDependencies"]

    for name in ("@fontsource/inter", "@fontsource/ibm-plex-mono"):
        assert re.fullmatch(r"\d+\.\d+\.\d+", dev[name])


def test_css_service_compiles_and_watches_typescript():
    compose = _compose_dev()

    assert "tsc --project tsconfig.json --watch" in compose
    # the healthcheck waits for the compiled app script
    assert "static/js/lmao.js" in compose


def test_typescript_packages_are_pinned_to_exact_versions():
    package = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))
    dev = package["devDependencies"]

    for name in ("typescript", "@types/node", "@types/alpinejs"):
        assert re.fullmatch(r"\d+\.\d+\.\d+", dev[name])


def test_playwright_is_pinned_to_an_exact_version():
    package = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))

    assert re.fullmatch(
        r"\d+\.\d+\.\d+", package["devDependencies"]["@playwright/test"]
    )


def test_every_image_of_a_compose_file_is_pinned_by_digest():
    files = [*ROOT.glob("compose*.yaml"), *(ROOT / "docker").glob("*.yaml")]
    images = [
        line.strip()
        for path in files
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip().startswith("image:")
    ]

    assert images
    assert all("@sha256:" in line for line in images), images


def test_the_base_compose_file_is_the_app_only():
    compose = (ROOT / "compose.yaml").read_text(encoding="utf-8")

    assert "ollama" not in compose
    assert "llamacpp" not in compose
    assert "host.docker.internal:host-gateway" in compose


def test_a_runtime_is_a_base_file_with_a_gpu_overlay_on_top():
    for runtime in ("ollama", "llamacpp"):
        base = (ROOT / "docker" / f"compose.{runtime}.yaml").read_text(encoding="utf-8")
        gpu = (ROOT / "docker" / f"compose.{runtime}-gpu.yaml").read_text(
            encoding="utf-8"
        )

        assert "ports:" not in base
        assert "driver: nvidia" in gpu
        assert "driver: nvidia" not in base


def test_llamacpp_runs_in_router_mode_and_reads_its_models_read_only():
    text = (ROOT / "docker" / "compose.llamacpp.yaml").read_text(encoding="utf-8")

    for flag in ("--models-dir", "--models-max", "--no-models-autoload", "--jinja"):
        assert flag in text
    assert "read_only: true" in text
    assert "create_host_path: false" in text
    gpu = (ROOT / "docker" / "compose.llamacpp-gpu.yaml").read_text(encoding="utf-8")
    assert re.search(r"server-cuda-v\d+\.\d+\.\d+@sha256:", gpu)


def test_compose_prod_sets_configurable_app_limits_only():
    prod = (ROOT / "compose.prod.yaml").read_text(encoding="utf-8")
    assert re.search(r'mem_limit: "\$\{LMAO_APP_MEM_LIMIT:-\d+[kmg]\}"', prod)
    assert re.search(r'cpus: "\$\{LMAO_APP_CPUS:-\d+(?:\.\d+)?\}"', prod)

    for runtime in ("ollama", "llamacpp"):
        base = (ROOT / "docker" / f"compose.{runtime}.yaml").read_text(encoding="utf-8")
        assert "mem_limit:" not in base
        assert "cpus:" not in base


def test_gpu_overlays_default_to_one_gpu():
    for runtime in ("ollama", "llamacpp"):
        gpu = (ROOT / "docker" / f"compose.{runtime}-gpu.yaml").read_text(
            encoding="utf-8"
        )
        assert 'count: "${LMAO_GPU_COUNT:-1}"' in gpu
        assert "count: all" not in gpu


def test_clean_sh_refuses_non_interactive_volume_reset():
    import subprocess

    result = subprocess.run(
        ["bash", str(ROOT / "scripts" / "dev" / "clean.sh"), "--volumes"],
        input="",
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode != 0
    assert "--yes" in (result.stderr + result.stdout)


def test_runtime_overlays_isolate_networks():
    for runtime in ("ollama", "llamacpp"):
        text = (ROOT / "docker" / f"compose.{runtime}.yaml").read_text(encoding="utf-8")
        assert "- runtime" in text
        assert "- default" in text

    llamacpp = (ROOT / "docker" / "compose.llamacpp.yaml").read_text(encoding="utf-8")
    ollama = (ROOT / "docker" / "compose.ollama.yaml").read_text(encoding="utf-8")
    assert "internal: true" in llamacpp
    ollama_lines = [
        line for line in ollama.splitlines() if not line.lstrip().startswith("#")
    ]
    assert not any("internal: true" in line for line in ollama_lines)


def test_compose_sets_json_file_log_rotation():
    for rel in (
        "compose.yaml",
        "docker/compose.ollama.yaml",
        "docker/compose.llamacpp.yaml",
    ):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "driver: json-file" in text
        assert 'max-size: "10m"' in text
        assert 'max-file: "3"' in text
