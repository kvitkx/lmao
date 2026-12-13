#!/usr/bin/env bash
# Run `docker compose` on the files of ENV, RUNTIME and GPU.
# Usage: compose.sh dev|prod ollama|llamacpp|none 0|1 COMPOSE_ARGS...
set -Eeuo pipefail
# shellcheck source=../lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/../lib.sh"
# shellcheck source=../compose-files.sh
source "$(dirname "${BASH_SOURCE[0]}")/../compose-files.sh"

[[ $# -ge 4 ]] || die "Usage: compose.sh dev|prod ollama|llamacpp|none 0|1 COMPOSE_ARGS..."

env="$1"
runtime="$2"
gpu="$3"
shift 3

compose_args "$env" "$runtime" "$gpu"
exec docker compose "${COMPOSE_ARGS[@]}" "$@"
