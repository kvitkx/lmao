#!/usr/bin/env bash
# Start the app, and the runtime beside it, for ENV, RUNTIME and GPU.
# Usage: up.sh dev|prod ollama|llamacpp|none 0|1
# llama.cpp reads the models of MODELS_DIR: a folder with .gguf files, mounted
# read-only.
set -Eeuo pipefail
# shellcheck source=../lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/../lib.sh"
# shellcheck source=../compose-files.sh
source "$(dirname "${BASH_SOURCE[0]}")/../compose-files.sh"

[[ $# -eq 3 ]] || die "Usage: up.sh dev|prod ollama|llamacpp|none 0|1"

env="$1"
runtime="$2"
gpu="$3"

# Dev and prod share the models volume and the GPU, so only one runs.
other=dev
if [[ "$env" == dev ]]; then
    other=prod
fi
compose_args "$other" none 0
if [[ -n "$(docker compose "${COMPOSE_ARGS[@]}" ps -q)" ]]; then
    die "$other is running: run 'make down ENV=$other' first (dev and prod share the models volume and the GPU)."
fi

compose_args "$env" "$runtime" "$gpu"

case "$runtime" in
    ollama)
        docker volume inspect ollama >/dev/null 2>&1 || docker volume create ollama >/dev/null
        ;;
    llamacpp)
        [[ -n "${MODELS_DIR:-}" ]] \
            || die "RUNTIME=llamacpp needs MODELS_DIR: the folder with your .gguf files."
        [[ -d "$MODELS_DIR" ]] || die "MODELS_DIR is not a directory: $MODELS_DIR."
        [[ -n "$(find "$MODELS_DIR" -name '*.gguf' | head -n 1)" ]] \
            || die "No .gguf file in $MODELS_DIR."
        MODELS_DIR="$(cd "$MODELS_DIR" && pwd)"
        export MODELS_DIR
        ;;
esac

docker compose "${COMPOSE_ARGS[@]}" up --build -d

port=2866
if [[ "$env" == dev ]]; then
    port=5000
fi
log "App is running at http://localhost:$port"
