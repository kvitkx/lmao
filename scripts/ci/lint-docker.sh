#!/usr/bin/env bash
# Lint the Dockerfile and validate every Compose combination.
set -Eeuo pipefail
# shellcheck source=../lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/../lib.sh"
# shellcheck source=../compose-files.sh
source "$(dirname "${BASH_SOURCE[0]}")/../compose-files.sh"

require_env HADOLINT_IMAGE

log "hadolint"
docker_tool \
    --network none \
    --entrypoint hadolint \
    "$HADOLINT_IMAGE" \
    --failure-threshold warning \
    Dockerfile

for variant in dev prod; do
    for runtime in none ollama llamacpp; do
        for gpu in 0 1; do
            # A GPU belongs to a runtime: compose_args refuses it without one.
            if [[ "$runtime" == none && "$gpu" == 1 ]]; then
                continue
            fi
            combo="variant=$variant runtime=$runtime gpu=$gpu"
            compose_args "$variant" "$runtime" "$gpu"

            log "compose config: $combo"
            # Only llama.cpp reads MODELS_DIR, and the path is not checked here.
            rendered="$(MODELS_DIR=/models docker compose --env-file /dev/null "${COMPOSE_ARGS[@]}" config)"

            # Only the app publishes a port, and only on the loopback interface.
            published="$(grep -c 'published:' <<<"$rendered" || true)"
            loopback="$(grep -c 'host_ip: 127.0.0.1' <<<"$rendered" || true)"
            [[ "$published" -gt 0 ]] \
                || die "$combo: no published ports found; the check is not seeing the config."
            [[ "$published" == 1 ]] \
                || die "$combo: $published published ports; only the app's may be published."
            [[ "$loopback" == 1 ]] \
                || die "$combo: a published port is not bound to 127.0.0.1."

            # The overlays do what their names say.
            if grep -q 'driver: nvidia' <<<"$rendered"; then
                reserved=1
            else
                reserved=0
            fi
            [[ "$reserved" == "$gpu" ]] \
                || die "$combo: the GPU reservation is $reserved."

            cuda=0
            if grep -q 'server-cuda' <<<"$rendered"; then
                cuda=1
            fi
            want_cuda=0
            if [[ "$runtime" == llamacpp && "$gpu" == 1 ]]; then
                want_cuda=1
            fi
            [[ "$cuda" == "$want_cuda" ]] \
                || die "$combo: the CUDA image is $cuda, expected $want_cuda."

            # The app is told about the runtime that is started, and about no other.
            for pair in ollama:OLLAMA_BASE_URL llamacpp:LLAMACPP_BASE_URL; do
                name="${pair%%:*}"
                variable="${pair#*:}"
                present=0
                if grep -q "$variable" <<<"$rendered"; then
                    present=1
                fi
                want=0
                if [[ "$runtime" == "$name" ]]; then
                    want=1
                fi
                [[ "$present" == "$want" ]] \
                    || die "$combo: $variable is $present, expected $want."
            done
        done
    done
done
