<div align="center">

# lmao

**Local Model Assessment Operator**

Benchmark local and API LLMs: a judge model grades answers blind against a reference, measures speed, and recommends the best fit.

[![Release](https://img.shields.io/github/v/release/kvitkx/lmao?style=flat-square&logo=github&logoColor=f6f8f7&labelColor=000000&color=2a292e)](https://github.com/kvitkx/lmao/releases)
[![License: MIT](https://img.shields.io/github/license/kvitkx/lmao?style=flat-square&logo=opensourceinitiative&logoColor=f6f8f7&labelColor=000000&color=2a292e)](https://raw.githubusercontent.com/kvitkx/lmao/refs/heads/main/LICENSE)
[![CI](https://img.shields.io/github/actions/workflow/status/kvitkx/lmao/ci.yml?branch=main&style=flat-square&label=ci&logo=githubactions&logoColor=f6f8f7&labelColor=000000)](https://github.com/kvitkx/lmao/actions/workflows/ci.yml)
[![Release build](https://img.shields.io/github/actions/workflow/status/kvitkx/lmao/release.yml?branch=main&style=flat-square&label=build&logo=githubactions&logoColor=f6f8f7&labelColor=000000)](https://github.com/kvitkx/lmao/actions/workflows/release.yml)
[![Security](https://img.shields.io/github/actions/workflow/status/kvitkx/lmao/security.yml?branch=main&style=flat-square&label=security&logo=githubactions&logoColor=f6f8f7&labelColor=000000)](https://github.com/kvitkx/lmao/actions/workflows/security.yml)

[![Python](https://img.shields.io/badge/python-3.12%2B-2a292e?style=flat-square&logo=python&logoColor=f6f8f7&labelColor=000000)](https://www.python.org/)
[![Ollama](https://img.shields.io/badge/ollama-0.18.0%2B-2a292e?style=flat-square&logo=ollama&logoColor=f6f8f7&labelColor=000000)](https://github.com/ollama/ollama/releases)
[![llama.cpp](https://img.shields.io/badge/llama.cpp-1.1.0%2B-2a292e?style=flat-square&logo=data%3Aimage%2Fsvg%2Bxml%3Bbase64%2CPHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHZpZXdCb3g9IjAgMCA1MTIgNTEyIj48cGF0aCBkPSJtNTEyIDMzNC41LTgxLjcgMTQxLjctLjEtLjFDNDE1LjggNDk4LjQgMzkxIDUxMiAzNjQuMyA1MTJIMTAyLjRsMTAyLjQtMTc3LjV6bS0zMDcuMiAwSDBMMTcwLjMgMzkuM2MxNC0yNC4zIDQwLTM5LjMgNjgtMzkuM2gxNTkuNXoiIGZpbGw9IiNmNmY4ZjciLz48L3N2Zz4%3D&logoColor=f6f8f7&labelColor=000000)](https://github.com/ggml-org/llama.cpp/releases)
[![ghcr.io](https://img.shields.io/badge/ghcr.io-kvitkx%2Flmao-2a292e?style=flat-square&logo=docker&logoColor=f6f8f7&labelColor=000000)](https://github.com/kvitkx/lmao/pkgs/container/lmao)
[![Docker Hub](https://img.shields.io/badge/docker%20hub-kvitkx%2Flmao-2a292e?style=flat-square&logo=docker&logoColor=f6f8f7&labelColor=000000)](https://hub.docker.com/r/kvitkx/lmao)

<!-- TODO: add a short screen recording (setup -> run -> results) as docs/assets/demo.gif
     and put it above the screenshot:
     <img src="docs/assets/demo.gif" alt="A full evaluation run: setup, progress and results" width="900"> -->
<img src="docs/assets/preview.png" alt="The results screen: the grading matrix, the comparison chart with medians and the recommendation" width="900">

</div>

## What it does

Select a judge model, candidate models, and your questions. `lmao` runs each candidate, has the judge grade each answer blind, measures speed, and recommends the fastest model that passes the quality threshold.

- **Blind grading:** the judge sees one answer at a time, never model names.
- **One local model at a time:** fits on a single GPU or CPU.
- **Deterministic scoring:** Python computes all scores and the recommendation; the judge writes only the summary.
- **Default rule:** grades run 0–100 (`70+` passes). `lmao` recommends the fastest model with at least a `70%` pass rate, or the highest median score if none reaches `70%`.
- **Resumable runs and export:** stop and resume any run, even after a restart, and export runs to JSON, JSONL, CSV, Markdown, PDF, or SQLite.

## Install

The interactive installer detects Docker, GPU, Ollama, llama.cpp, and `uv`, then lets you choose **prebuilt Docker**, **Docker Compose**, or **local `uv`** (for both Web UI and headless CLI).

### macOS & Linux

```bash
curl -fsSL https://raw.githubusercontent.com/kvitkx/lmao/main/scripts/install.sh | bash
```

### Windows (PowerShell)

```powershell
irm https://raw.githubusercontent.com/kvitkx/lmao/main/scripts/install.ps1 | iex
```

Open **http://localhost:2866** when running the web UI.

<details>
<summary>Pass flags non-interactively</summary>

```bash
# macOS & Linux
curl -fsSL https://raw.githubusercontent.com/kvitkx/lmao/main/scripts/install.sh | bash -s -- --mode prebuilt --yes
```

```powershell
# Windows (PowerShell)
& ([scriptblock]::Create((irm https://raw.githubusercontent.com/kvitkx/lmao/main/scripts/install.ps1))) -Mode prebuilt -Yes
```

GitHub Releases also attach `lmao-assets-<tag>.tar.gz` (and `.sha256`) so the local `uv` mode needs no Node.js or Make.

</details>

## Manual setup (Docker Compose)

Requires Docker with Compose v2, GNU Make, and Bash (or Python 3.12–3.15 for host runs without Docker). Install the NVIDIA Container Toolkit only for `GPU=1`.

App only (connect an existing provider in Settings):

```bash
git clone https://github.com/kvitkx/lmao.git
cd lmao

make up
```

Open **http://localhost:2866**. Stop with `make down`. Run `make help` for all commands.

- **Host runtime:** connect a runtime on your host in Settings at `http://host.docker.internal:11434` ([Ollama](https://ollama.com/)) or `http://host.docker.internal:8080` ([llama.cpp](https://llama.app/)). On Linux, bind Ollama to the Docker bridge address (or firewall port `11434` — Ollama has no authentication).
- **Download Ollama models:** run `make pull MODEL=MODEL_NAME`.
- **Docker image without cloning:** pull `ghcr.io/kvitkx/lmao` or see [Docker Hub](https://hub.docker.com/r/kvitkx/lmao). Images support `linux/amd64` and `linux/arm64`.
- **Development or host `uv` run:** see [CONTRIBUTING](CONTRIBUTING.md).
- **Data storage:** Compose stores history, providers, and keys in the `app_data` volume (`/app/data`). Prebuilt single-container runs use `lmao_data`.
- **Backups and reset:** run `make backup` (writes `backups/*.tar.gz`) and `make restore FILE=<path>` to back up or restore `app_data`. `make reset` asks for confirmation (pass `YES=1` to skip).

## Providers

Connect at least one provider for the judge and candidate models:

- **Ollama and llama.cpp:** run via `make up RUNTIME=...` or connect an existing server in Settings. Ollama models ending in `-cloud` or `:cloud` run on Ollama's cloud.
- **OpenAI-compatible API** (OpenAI, OpenRouter, vLLM, LM Studio): add base URL, API key, and optional token prices in Settings. Click `test` to check the model list, structured output, and seed support.
- **Lanes:** local providers default to `exclusive` (one model in memory at a time); remote providers default to `parallel`. You can override this in Settings. A judge on its own hardware grades while the candidates answer. Judges that share hardware take turns.
- **Privacy and keys:** `lmao` sends no data to a network provider or Ollama cloud until you confirm its address. API keys stay on the server (or come from `LMAO_SECRET_<ID>`). See [SECURITY](SECURITY.md).

## More

- [DESIGN](docs/DESIGN.md): UI specification
- [CONTRIBUTING](CONTRIBUTING.md): development, tests, commits, and releases
- [SECURITY](SECURITY.md): security model and vulnerability reporting (`lmao` has no authentication; do not expose its port to a network)
- [OPERATIONS](docs/OPERATIONS.md): backups, recovery, migration, hardware sizing, compatibility, and logging
- [CLI](docs/cli.md): headless runner, resume, validation, and export
- [Docker Hub](https://hub.docker.com/r/kvitkx/lmao) · [Releases](https://github.com/kvitkx/lmao/releases)

## License

[MIT](LICENSE)