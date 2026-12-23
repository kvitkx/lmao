#!/usr/bin/env bash
# Audit locked production dependencies with pip-audit.
set -Eeuo pipefail
# shellcheck source=../lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/../lib.sh"

require_env CI_DEV_IMAGE

output="$(mktemp)"

# shellcheck disable=SC2317,SC2329
remove_output() {
    rm -f -- "$output"
}
on_exit remove_output

status=0
docker run --rm \
    --env XDG_CACHE_HOME=/tmp/.cache \
    --workdir /app \
    "$CI_DEV_IMAGE" \
    sh -ec '
        uv export \
            --quiet \
            --locked \
            --no-dev \
            --no-emit-project \
            --format requirements-txt \
            --output-file /tmp/requirements-audit.txt
        # CVE-2026-137940 (Pillow <=13.1.0, ImageMath INT32_MIN/-1 on crafted TIFF):
        # unreachable here — core/pdf.py renders vector PDFs only and never calls
        # ImageMath or decodes untrusted images. Remove once Pillow >=13.1.1 is locked.
        pip-audit \
            --require-hashes \
            --progress-spinner off \
            --ignore-vuln CVE-2026-137940 \
            --format markdown \
            -r /tmp/requirements-audit.txt
    ' | tee "$output" || status=$?

{
    echo "### Dependency audit"
    echo
    if [[ -s "$output" ]]; then
        cat "$output"
    elif [[ "$status" == 0 ]]; then
        echo "No known vulnerabilities found."
    else
        echo "pip-audit failed (exit $status). See the job log."
    fi
    echo
} | report_details

exit "$status"