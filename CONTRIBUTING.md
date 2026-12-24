# Contributing

## Setup

Requires Docker with Compose v2, GNU Make, and Bash. Host Node is not needed. Run `make help` to see all commands.

- Docker dev mode with hot reload: run `make up ENV=dev` and open **http://localhost:5000**. Add `RUNTIME=ollama` or `RUNTIME=llamacpp MODELS_DIR=/path/to/gguf` to start a runtime beside the app.
- Host run without Docker: install [uv](https://docs.astral.sh/uv/) and run `make run-gui` for the web UI or `make run-cli ARGS="..."` for the CLI (Python 3.12 to 3.15). This builds front-end assets in Docker when missing (`make -B css` forces a rebuild). Connect a provider in Settings or set `OLLAMA_BASE_URL` / `LLAMACPP_BASE_URL`.

## Checks

Run `make test` while working (`make test ARGS="-k export"` filters pytest).

Before opening a pull request, run:

```bash
make format
make ci
```

- `make check` runs `make ci` without the online `zizmor` check.
- Workflows call `make report-TARGET` from `ci.mk` (`make check-parity` enforces this). Never put check logic directly in workflow files.
- `make build-prod test-dom` runs Playwright smoke tests (`tests/dom/`) against the production image with mocked `/api` calls. Put unit logic in `tests/js/` and `tests/*.py`.
- For dependency updates, security alerts, and release automation, see [docs/MAINTENANCE.md](docs/MAINTENANCE.md).

## Branches, commits, and pull requests

- Branch format: `<type>/<short-kebab-description>`.
- Commit format: `<type>(<scope>): <summary>` ([Conventional Commits](https://www.conventionalcommits.org)), imperative, lowercase, no trailing period, max 64 characters. Use `!` for breaking changes.
- Types: `feat`, `fix`, `refactor`, `perf`, `test`, `docs`, `build`, `ci`, `chore`. Scopes: `core`, `api`, `ui`, `cli`, `deps`, `ci`, `docker`.
- PR titles follow the commit format and 64-character limit so the full title shows on GitHub.

## Releases

Run `make bump PART=patch|minor|major` from a clean `main` that matches `origin/main`. This updates `pyproject.toml` and `uv.lock` on `chore/bump-X.Y.Z` and opens the release PR. Merging that PR publishes the release. Run `make release-plan` to preview the tag.

## Repository rules

- Keep coverage at or above `fail_under` in `pyproject.toml`.
- The `Dockerfile` `FROM python:` tag must fall within the `requires-python` range. `make check-python` checks this rule.
- Update `@playwright/test` in `package.json` and the `dom-test` tag in `Dockerfile` together (`make check-playwright`).
- Keep `compose.`-prefixed filenames for Compose overlays so Dependabot tracks image digests (`scripts/compose-files.sh`). Pin images by digest and bind only the app port on `127.0.0.1`.
- Never edit `uv.lock` or `package-lock.json` by hand. Regenerate `package-lock.json` in Docker:

```bash
docker run --rm --user "$(id -u):$(id -g)" --env HOME=/tmp \
  --volume "$PWD:/app" --workdir /app \
  "$(make -s print-NODE_IMAGE)" \
  npm install --package-lock-only --ignore-scripts --no-audit --no-fund
```

- `app.py` (web) and `cli.py` (headless CLI) are the entry points; `cli_render.py` handles terminal rendering only; `api/` holds HTTP blueprints; `core/` never imports `api/` (tested).
- Provider kinds live in `PROVIDER_KINDS` (`core/kinds.py`) and resolve via `ProviderResolver` (`core/provider.py`).
- Runs use `Project` (`core/project.py`) and append-only `Store` (`core/store.py`). Update `FORMAT` / `FORMAT_VERSION` together with `types/results.d.ts` on schema changes.
- TypeScript in `frontend/` compiles to `static/js/`. Register new slices from `frontend/slices/` in `frontend/lmao.ts` and `frontend/slices/self.ts`. Do not use `enum` or `namespace`.
- `static/css/app.css`, `static/vendor/`, `static/fonts/`, and `static/js/` are generated and never committed. List dynamic Tailwind classes in `@source inline(...)` in `static/css/input.css`.
- Never load external page assets or render model output as HTML (see [SECURITY.md](SECURITY.md)).
- Never edit `tests/fixtures/llamacpp/` by hand. Capture new fixtures with `LLAMACPP_IMAGE=<image> MODELS_DIR=<path> make capture-llamacpp`.