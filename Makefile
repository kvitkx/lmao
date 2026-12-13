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

.PHONY: help up run pull logs shell down format test css clean reset bump release-plan capture-llamacpp


##@ General

help: ##> Show this help message.
	@awk 'BEGIN {FS = ":.*?##> "} /^##@/ { printf("\n\033[1;33m%s\033[0m\n", substr($$0, 5)); next; } /^[a-zA-Z0-9_.-]+:.*?##> / { printf("  \033[36m%-20s\033[0m %s\n", $$1, $$2); }' $(MAKEFILE_LIST)
	@printf '\n\033[1;33mVariables\033[0m\n'
	@printf '  \033[36m%-20s\033[0m %s\n' \
		'ENV=dev|prod' 'Environment for up, logs, shell and pull (default: prod). down also takes ENV=all.' \
		'RUNTIME=...' 'ollama, llamacpp or none (default): the runtime that starts beside the app.' \
		'GPU=1' 'NVIDIA GPU for the runtime (needs NVIDIA Container Toolkit and RUNTIME=ollama or llamacpp).' \
		'MODELS_DIR=path' 'Folder with .gguf files for RUNTIME=llamacpp (mounted read-only).' \
		'MODEL=name' 'Model to download with pull.' \
		'ARGS=...' 'Arguments for pytest in test, for example ARGS="-k export -x".' \
		'PART=...' 'Version part for bump: patch, minor or major (plus alpha, beta, rc or stable).'


##@ Environment

up: ##> Start the app: ENV=dev|prod, RUNTIME=ollama|llamacpp|none, GPU=1, MODELS_DIR=...
	scripts/dev/up.sh $(ENV) $(RUNTIME) $(GPU)

run: static/css/app.css ##> Run on the host with uv (builds the css in Docker if needed).
	uv run --locked flask --app app run

pull: ##> Pull a model into the running Ollama (make pull MODEL=name).
	@test -n "$(MODEL)" || { echo "Usage: make pull MODEL=name" >&2; exit 1; }
	$(COMPOSE) $(ENV) ollama 0 exec ollama ollama pull "$(MODEL)"

logs: ##> Follow logs (the runtime's too with RUNTIME=...).
	$(COMPOSE) $(ENV) $(RUNTIME) $(GPU) logs -f

shell: ##> Open bash in app.
	$(COMPOSE) $(ENV) $(RUNTIME) $(GPU) exec app /bin/bash

# A runtime that is not in the files is an orphan and --remove-orphans stops it,
# so `make down` ends whatever `make up` started.
down: ##> Stop the environment (ENV=all stops dev and prod).
ifeq ($(ENV),all)
	$(COMPOSE) dev none 0 down --remove-orphans
	$(COMPOSE) prod none 0 down --remove-orphans
else
	$(COMPOSE) $(ENV) none 0 down --remove-orphans
endif


##@ Code

format: ##> Fix and format Python files (changes source!).
	scripts/dev/format.sh

test: ##> Run Python and JS tests, no coverage.
	scripts/dev/test.sh $(ARGS)

# What the css stage of the Dockerfile reads (see its COPY lines).
CSS_SOURCES := Dockerfile package.json package-lock.json tsconfig.json scripts/build-assets.sh \
    static/css/input.css $(shell find frontend types templates -type f)

# Rebuilt only when a source is newer. `touch`: a BuildKit cache hit exports the
# files with their old time, and this rule would then run on every call.
static/css/app.css: $(CSS_SOURCES)
	docker buildx build --target assets-out --output type=local,dest=static .
	@touch $@

# Hidden from help: `make dev` and `make run` build the css themselves.
# `make -B css` forces a rebuild (for example after deleting static/fonts).
css: static/css/app.css


# Rare maintenance: capture the llama.cpp fixtures again after an image bump.
# Needs LLAMACPP_IMAGE and MODELS_DIR (absolute path), see scripts/dev/capture-llamacpp.sh.
capture-llamacpp:
	scripts/dev/capture-llamacpp.sh

##@ Cleanup

clean: ##> Remove reports and caches.
	scripts/dev/clean.sh

reset: ##> Clean + remove containers, prod history, saved providers and keys (models are kept).
	scripts/dev/clean.sh --volumes

##@ Release

bump: ##> Bump the version and open the release PR.
	scripts/dev/bump.sh $(PART)

release-plan: ##> Show the tag the current version would release.
	scripts/release/plan.sh

include ci.mk