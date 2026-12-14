# shellcheck shell=bash
# The Compose files of a combination. Source it after lib.sh, do not execute it.
#   compose_args ENV RUNTIME GPU    sets COMPOSE_ARGS to the `-f` options
# ENV is dev or prod, RUNTIME is ollama, llamacpp or none, GPU is 0 or 1.
# Files: compose.yaml, compose.ENV.yaml, then docker/compose.RUNTIME.yaml and,
# with GPU=1, docker/compose.RUNTIME-gpu.yaml on top of it, so a runtime is
# defined once. The names are not style: Dependabot only reads files matching
# (docker-)?compose(-[\w]+)?(?>\.[\w-]+)?\.ya?ml — at most one extra segment
# after "compose" — so any other name silently drops the image pins from
# updates.

# shellcheck disable=SC2034
COMPOSE_ARGS=()

compose_args() {
    local env="$1" runtime="$2" gpu="$3"

    case "$env" in
        dev | prod) ;;
        *) die "ENV must be dev or prod, not \"$env\"." ;;
    esac
    case "$runtime" in
        ollama | llamacpp | none) ;;
        *) die "RUNTIME must be ollama, llamacpp or none, not \"$runtime\"." ;;
    esac
    case "$gpu" in
        0 | 1) ;;
        *) die "GPU must be 0 or 1, not \"$gpu\"." ;;
    esac

    COMPOSE_ARGS=(-f compose.yaml -f "compose.${env}.yaml")
    if [[ "$runtime" != none ]]; then
        COMPOSE_ARGS+=(-f "docker/compose.${runtime}.yaml")
        if [[ "$gpu" == 1 ]]; then
            COMPOSE_ARGS+=(-f "docker/compose.${runtime}-gpu.yaml")
        fi
    elif [[ "$gpu" == 1 ]]; then
        die "GPU=1 needs RUNTIME=ollama or RUNTIME=llamacpp."
    fi
}
