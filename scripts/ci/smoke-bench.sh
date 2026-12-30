#!/usr/bin/env bash
# Run the CPU-only smoke benchmark inside the dev image without network access.
set -Eeuo pipefail
# shellcheck source=../lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/../lib.sh"

require_env CI_DEV_IMAGE

output="$(
    docker run --rm \
        --network none \
        --workdir /app \
        "$CI_DEV_IMAGE" \
        python scripts/ci/smoke-bench.py
)"
printf '%s\n' "$output"
report_details <<< "$output"
