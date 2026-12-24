SHELL := /bin/bash
.SHELLFLAGS := -eu -o pipefail -c
MAKEFLAGS += --no-print-directory
.NOTPARALLEL:
.DEFAULT_GOAL := help

export UID := $(shell id -u)
export GID := $(shell id -g)

# What up, logs, shell and down act on. The same defaults everywhere, so
# `make up` and `make down` always meet; scripts/compose-files.sh checks them.
ENV     ?= prod
RUNTIME ?= none
GPU     ?= 0

COMPOSE := scripts/dev/compose.sh

.PHONY: help up up-cli run-gui run-cli pull logs shell down format test css backup restore clean reset bump release-plan capture-llamacpp


help:
	@printf 'Usage: make <target> [VAR=value ...]\n'
	@printf '       In target descriptions: VAR=<value> is required; [VAR ...] is optional.\n'
	@printf '\n\033[1;33mExamples\033[0m\n'
	@printf '  \033[36m%-45s\033[0m %s\n' \
		'make up' 'Start the app (prod, no runtime)' \
		'make up ENV=dev RUNTIME=ollama' 'Start dev app with Ollama runtime' \
		'make pull ENV=dev MODEL=gemma3:1b' 'Download a model into that Ollama runtime' \
		'make up RUNTIME=llamacpp MODELS_DIR=./models' 'Start prod app with llama.cpp runtime' \
		'make format && make test' 'Format and run tests before a PR'
	@awk 'BEGIN {FS = ":.*?##> "} /^##@/ { printf("\n\033[1;33m%s\033[0m\n", substr($$0, 5)); next; } /^[a-zA-Z0-9_.-]+:.*?##> / { printf("  \033[36m%-15s\033[0m %s\n", $$1, $$2); }' $(MAKEFILE_LIST)
	@printf '\n\033[1;33mVariables\033[0m\n'
	@printf '  \033[36m%-15s\033[0m %s\n' \
		'ENV' 'dev | prod (default: prod; down also accepts all)' \
		'RUNTIME' 'ollama | llamacpp | none (default: none)' \
		'GPU' '0 | 1 — NVIDIA GPU (default: 0; needs Container Toolkit)' \
		'MODELS_DIR' 'Folder with .gguf files for RUNTIME=llamacpp (read-only)' \
		'MODEL' 'Model name to download (required for pull)' \
		'ARGS' 'Arguments for run-cli, up-cli, or pytest (e.g. ARGS="validate p.jsonl")' \
		'OUT' 'Output path for backup (default: backups/lmao-<timestamp>.tar.gz)' \
		'FILE' 'Backup archive path for restore' \
		'YES' 'Set to 1 to skip confirmation prompts for reset/restore' \
		'PART' 'patch | minor | major (+ alpha | beta | rc | stable)'
	@printf '\nTip: pass the same ENV, RUNTIME, and GPU to logs and shell as you used for up.\n'


##@ Docker

up: ##> Start the app and optional runtime [ENV RUNTIME GPU MODELS_DIR]
	scripts/dev/up.sh $(ENV) $(RUNTIME) $(GPU)

up-cli: ##> Run the headless CLI in Docker [ENV RUNTIME GPU MODELS_DIR ARGS]
	@$(COMPOSE) $(ENV) $(RUNTIME) $(GPU) run --rm $(if $(shell [ -t 0 ] && echo y),,-T) \
		-v "$(CURDIR):/work" -w /work -u "$$(id -u):$$(id -g)" \
		-e LMAO_DATA_DIR=/work/data \
		app python cli.py $(ARGS)

# A runtime that is not in the files is an orphan and --remove-orphans stops it,
# so `make down` ends whatever `make up` started.
down: ##> Stop containers (ENV=all stops dev and prod) [ENV]
ifeq ($(ENV),all)
	$(COMPOSE) dev none 0 down --remove-orphans
	$(COMPOSE) prod none 0 down --remove-orphans
else
	$(COMPOSE) $(ENV) none 0 down --remove-orphans
endif

pull: ##> Download a model into Ollama runtime: MODEL=<name> [ENV]
	@test -n "$(MODEL)" || { echo "Usage: make pull MODEL=name" >&2; exit 1; }
	$(COMPOSE) $(ENV) ollama 0 exec ollama ollama pull "$(MODEL)"

logs: ##> Follow container logs [ENV RUNTIME GPU]
	$(COMPOSE) $(ENV) $(RUNTIME) $(GPU) logs -f

shell: ##> Open bash in the app container [ENV RUNTIME GPU]
	$(COMPOSE) $(ENV) $(RUNTIME) $(GPU) exec app /bin/bash


##@ Local (uv)

run-gui: static/css/app.css ##> Run the web UI on host with uv (builds CSS in Docker if missing)
	uv run --locked flask --app app run

run-cli: ##> Run the headless CLI on host with uv [ARGS]
	@uv run --locked python cli.py $(ARGS)


##@ Code

format: ##> Fix and format Python files (modifies source)
	scripts/dev/format.sh

test: ##> Run Python and JS tests without coverage [ARGS]
	scripts/dev/test.sh $(ARGS)

ci: ##> Run all CI checks locally (requires gh login)

# What the css stage of the Dockerfile reads (see its COPY lines).
CSS_SOURCES := Dockerfile package.json package-lock.json tsconfig.json scripts/build-assets.sh \
    static/css/input.css $(shell find frontend types templates -type f)

# Rebuilt only when a source is newer. `touch`: a BuildKit cache hit exports the
# files with their old time, and this rule would then run on every call.
static/css/app.css: $(CSS_SOURCES)
	docker buildx build --target assets-out --output type=local,dest=static .
	@touch $@

# Hidden from help: `make up ENV=dev` and `make run-gui` build the css themselves.
# `make -B css` forces a rebuild (for example after deleting static/fonts).
css: static/css/app.css


# Rare maintenance: capture the llama.cpp fixtures again after an image bump.
# Needs LLAMACPP_IMAGE and MODELS_DIR (absolute path), see scripts/dev/capture-llamacpp.sh.
capture-llamacpp:
	scripts/dev/capture-llamacpp.sh

##@ Cleanup

clean: ##> Remove reports and caches
	scripts/dev/clean.sh

backup: ##> Back up prod app_data volume (SQLite history, settings, keys) [OUT]
	scripts/dev/backup.sh $(OUT)

restore: ##> [!] Restore prod app_data volume from archive: FILE=<path> [YES=1]
	@test -n "$(FILE)" || { echo "Usage: make restore FILE=backups/archive.tar.gz [YES=1]" >&2; exit 1; }
	scripts/dev/restore.sh $(if $(filter 1 true yes,$(YES)),--yes,) "$(FILE)"

reset: ##> [!] Delete caches, containers, prod history, saved providers, keys [YES=1]
	scripts/dev/clean.sh --volumes $(if $(filter 1 true yes,$(YES)),--yes,)

##@ Release

bump: ##> Bump version and open release PR: PART=<part>
	scripts/dev/bump.sh $(PART)

release-plan: ##> Show the release tag for the current version
	scripts/release/plan.sh

include ci.mk