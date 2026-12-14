# Contributing

## Setup

Requires Docker with Compose v2, GNU Make and Bash. Everything runs through Docker; Node is not needed on the host. `make help` lists the commands and the variables they accept (`ENV`, `RUNTIME`, `GPU`, `MODELS_DIR`, `MODEL`, `ARGS`, `PART`); keep that list in `Makefile` up to date when you add one.

- `make up ENV=dev`: the app with hot reload on http://localhost:5000 (add `RUNTIME=ollama` or `RUNTIME=llamacpp MODELS_DIR=...` for a runtime beside it). It rebuilds `static/css/app.css` and `static/js/` whenever a template, a script or `static/css/input.css` changes.
- `make run`: the app on the host with [uv](https://docs.astral.sh/uv/) (it installs Python 3.15). It builds the front-end files in Docker when they are missing or outdated; `make css` does only that, `make -B css` forces it. Without Docker the page has no styles. Nothing is connected until you add a provider in the settings or set `OLLAMA_BASE_URL` (or `LLAMACPP_BASE_URL`), for example `OLLAMA_BASE_URL=http://localhost:11434 make run`.

## Workflow

While you work, `make test` runs the Python and JS tests without coverage (`make test ARGS="-k export"` passes `ARGS` to pytest). Run it after every change.

Before every commit:

```bash
make format    # changes files: review git diff
make ci        # exactly what GitHub CI runs; must pass for each commit
```

`make ci` takes the GitHub token from `gh auth token` (or `GH_TOKEN`) and passes it only to the zizmor container. It ends with a table of every check; the full report (tests, coverage, audit, Trivy) is in `reports/summary.md`.

## CI and make

Workflows contain no check logic: they only call `make report-TARGET`, and the targets each workflow runs are listed in `ci.mk`.

| Workflow | Runs | Locally |
|---|---|---|
| `ci.yml` (pull requests) | `CI_JOBS` | `make ci` |
| `security.yml` (daily) | `SECURITY_JOBS` | `make security` |
| `release.yml` (push to `main`) | `RELEASE_JOBS` | `make test-image` (after `make build-prod`) |

- To add a check, add a make target and list it in `ci.mk`; never add commands to a workflow. `make check-parity` (part of `make ci`) fails when a workflow and `ci.mk` disagree.
- `make check` is `make ci` without the online zizmor audit (no token). `make report-TARGET` runs one target the way CI does. Checks run with `make -k`, so one run reports every failure.
- `make help` lists only everyday commands. Describe a new CI target with a plain `#` comment in `ci.mk`, not `##>`.
- The Security workflow does not run on pull requests. After changing it or its scripts, run `make security`, then `gh workflow run security.yml --ref <branch>`. GitHub disables it after 60 days without repository activity (Dependabot merges do not count): re-enable it in the Actions tab.
- A failing `audit-npm` means a vulnerable npm package has a fix: merge the Dependabot security PR, or bump the package in `package.json` and regenerate the lockfile (see below).
- A failing `scan-published` means the published image needs a new release, usually for a base image fix already on `main`: run `make bump`.
- `scan-image` sorts findings into *to fix* (the newest base image does not have them: rebuild or bump) and *waiting* (the newest base image has them too). *Waiting* only warns until the base image is older than `BASE_MAX_AGE_DAYS` (30, set in `ci.mk`).

- `make test-image` also runs a browser smoke test (`tests/dom/`): Chromium from the Playwright image (the `dom-test` stage of the `Dockerfile`) drives the production image, and every `/api` call is mocked, so Ollama is not needed. Locally: `make build-prod test-dom`. A test fails when the page logs an error. Keep it small: it checks that the page and its Alpine glue work (boot, a fold, stop and resume, the estimate); the logic belongs in `tests/js` and `tests/*.py`.

## Branches, commits, pull requests

- Branch: `<type>/<short-kebab-description>`, for example `feat/cloud-judge`. A version bump uses `chore/bump-X.Y.Z`.
- Commit: `<type>(<scope>): <summary>` ([Conventional Commits](https://www.conventionalcommits.org)), imperative, lowercase, no trailing period, at most 72 characters. Mark breaking changes with `!`: `refactor(core)!: change the results schema`. One logical change per commit, with its tests.
- Types: `feat`, `fix`, `refactor`, `perf`, `test`, `docs`, `build`, `ci`, `chore`. The scope is optional (`core`, `api`, `ui`, `deps`, `ci`, `docker`).
- The PR title follows the commit format. Describe what changed, why and how you verified it. Open the PR when every commit passes `make ci`.

## Versions and releases

Only change the version with `make bump PART=patch|minor|major`. Run it from a clean `main` that matches `origin/main`. It commits `pyproject.toml` and `uv.lock` on a `chore/bump-X.Y.Z` branch and opens the release PR (label `release`); merging that PR releases the version, so never mix it with other changes. Dependabot merges do not create releases. `auto-bump.yml` opens that PR automatically, Mondays 05:46 UTC, when every commit since the newest tag is `fix`, `ci`, `docs`, `chore(deps)` or `chore(ci)`; anything else keeps the release manual (see docs/MAINTENANCE.md).

Prereleases: `make bump PART="patch rc"` (`1.2.3rc1` is released as `v1.2.3-rc.1`); `make bump PART=stable` makes the final version. `make release-plan` shows the tag the current version would release.

## Rules of the repository

- Coverage must stay at or above `fail_under` in `pyproject.toml` (measured by `make ci`).
- Python version: the `Dockerfile` `FROM python:` line and `requires-python` change together (`make check-python`).
- Node image: the `css-deps` stage of the `Dockerfile` is the only Node pin, updated by the Dependabot runtime group; CI runs npm tools on the same Node that builds the app.
- Compose: `compose.yaml` is the app only, `compose.dev.yaml` and `compose.prod.yaml` add the environment, and a runtime is an overlay in `docker/` (`compose.ollama.yaml`, `compose.llamacpp.yaml`, each with a `-gpu` overlay on top). `scripts/compose-files.sh` picks the files for `make up` and for `make check-image`, whose lint validates every combination (ten). Every image is pinned by digest and only the app publishes a port, on `127.0.0.1`. A new runtime is an overlay, a case in `compose-files.sh` and a line in the lint. The `compose.`-prefixed names are required: Dependabot updates only files it recognizes as compose files.
- Playwright version: `@playwright/test` in `package.json` and the tag of the `dom-test` stage of the `Dockerfile` change together (`make check-playwright`).
- Workflows call make only as a single-line `run: make report-TARGET` (`make check-parity`).
- Makefile recipes start with exactly one tab. New scripts are executable (`chmod +x`, `git add --chmod=+x`) and source `scripts/lib.sh` (`log`, `die`, `require_env`, `on_exit` instead of their own traps).
- Do not edit `uv.lock` or `package-lock.json` by hand. Front-end packages are pinned to exact versions in `package.json`; after changing it, regenerate the lockfile in Docker:

  ```bash
  docker run --rm --user "$(id -u):$(id -g)" --env HOME=/tmp \
    --volume "$PWD:/app" --workdir /app \
    "$(make -s print-NODE_IMAGE)" \
    npm install --package-lock-only --ignore-scripts --no-audit --no-fund
  ```

- Back end: `app.py` is only the entry point. The HTTP API is the `api/` package: `create_app()` builds the shared `Services` (`api/services.py`) and registers one blueprint per feature. Judge providers are classes in `api/providers.py`: a new one is a class and an entry in `JUDGE_KINDS`, not a new `if` in an endpoint. `core/` never imports `api/` (a test checks it). A run resolves provider ids from the project via `ProviderResolver`: `core/candidate.py` and `core/judging.py` run stages directly against the `Store`, and `core/evaluator.py` composes those stages. A run is defined by a `Project` (`core/project.py`: typed JSONL, one record per setup section, validated by `parse_project`) and its results are rows of a `Store` (`core/store.py`: SQLite, rows are only added, never changed). A step is finished when its row exists, so nothing else tracks the state of a run. Change `FORMAT` in `core/project.py` or `FORMAT_VERSION` in `core/store.py` together with `types/results.d.ts` when a format changes.
- Front end: TypeScript in `frontend/`, compiled to `static/js/`. The pure helpers (no DOM, no Alpine) are the modules next to it (`names`, `run`, `markdown`, `report`, `cases`, `remote`, ...), each with a test file in `tests/js/`. The state of the page is split into slices in `frontend/slices/`: one object per concern, joined by `mix()` in `frontend/lmao.ts`, which copies property descriptors so getters stay live. A new slice is a new file, a line in `lmao.ts` and a line in `slices/self.ts`. No `enum` or `namespace`: Node runs the tests by stripping types. `make typecheck-js` runs `tsc`.
- Styles live in `static/css/input.css`. `static/css/app.css`, `static/vendor/`, `static/fonts/` and `static/js/` are generated and never committed.
- The CSS build finds class names by scanning `templates/` and `frontend/`. A class composed from a variable (as `nav_toggle` does) is invisible to the scan: list it in the `@source inline(...)` line of `input.css`.
- The page loads nothing from another host (a test checks `index.html`). A new front-end file comes from an npm package through `scripts/build-assets.sh`.
- Nothing from a model is written as HTML: no `innerHTML`, `outerHTML`, `insertAdjacentHTML` or `x-html` (tests check this).
- `tests/fixtures/llamacpp/` is captured from a real server and never edited by hand: after every bump of the llama.cpp image run `LLAMACPP_IMAGE=<pinned image> MODELS_DIR=<absolute path with a small .gguf> make capture-llamacpp`, then review and commit the result. The script pins ids and wall-clock values, so a new capture differs only where the server changed. The provider parses only the fields these files contain.
- Security issues: see [SECURITY.md](SECURITY.md), not a public issue.