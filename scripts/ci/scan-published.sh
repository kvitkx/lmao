#!/usr/bin/env bash
# Scan the published image with Trivy: the latest tag and the current X.Y tag.
# Tags that point to the same digest are scanned once.
# SARIF_FILE (optional) receives the report for the latest tag.
set -Eeuo pipefail
# shellcheck source=../lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/../lib.sh"

require_env PUBLISHED_IMAGE

# Check once whether the Dockerfile on main already pins the newest base digest.
base_fixed=0
base_line="$(
    sed -nE 's/^FROM[[:space:]]+([^@[:space:]]+)@(sha256:[0-9a-f]+)[[:space:]]+AS[[:space:]]+base[[:space:]]*$/\1 \2/p' \
        Dockerfile | head -n1
)"
if [[ -n "$base_line" ]]; then
    read -r base_ref pinned_digest <<<"$base_line"
    newest_digest="$(docker buildx imagetools inspect "$base_ref" --format '{{.Manifest.Digest}}' 2>/dev/null || true)"
    if [[ -n "$newest_digest" && "$pinned_digest" == "$newest_digest" ]]; then
        log "Dockerfile already pins the newest $base_ref ($pinned_digest)."
        base_fixed=1
    fi
fi

version="$(project_version)"
# 1.2.3 -> 1.2, 1.2.3rc1 -> 1.2
minor="${version%.*}"

status=0
seen=" "

for tag in latest "$minor"; do
    ref="$PUBLISHED_IMAGE:$tag"

    digest="$(docker buildx imagetools inspect "$ref" --format '{{.Manifest.Digest}}' 2>/dev/null || true)"
    if [[ -z "$digest" ]]; then
        [[ "$tag" != latest ]] || die "Cannot resolve $ref. Is a release published?"
        warn "Skipping $ref: tag is not published."
        continue
    fi

    if [[ "$seen" == *" $digest "* ]]; then
        log "$ref has the same digest as a scanned tag, skipping."
        continue
    fi
    seen+="$digest "

    sarif=""
    if [[ "$tag" == latest ]]; then
        sarif="${SARIF_FILE:-}"
    fi

    log "Pulling $ref"
    docker pull --quiet "$ref" >/dev/null

    SCAN_IMAGE="$ref" SARIF_FILE="$sarif" BASE_FIXED_ON_MAIN="$base_fixed" scripts/ci/scan-image.sh || status=1
done

exit "$status"