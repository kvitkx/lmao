#!/usr/bin/env bash
# Scan the published image with Trivy: latest, the current X.Y tag, and the
# current prerelease tag when pyproject.toml holds an a/b/rc version.
# Tags that point to the same digest are scanned once.
# SARIF_FILE (optional) receives the report for the latest tag.
set -Eeuo pipefail
# shellcheck source=../lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/../lib.sh"

require_env PUBLISHED_IMAGE

# Retry transient GHCR inspection failures before treating a tag as missing.
inspect_digest() {
    local ref="$1"
    local attempt digest
    for attempt in 1 2 3; do
        if digest="$(docker buildx imagetools inspect "$ref" --format '{{.Manifest.Digest}}' 2>/dev/null)" \
            && [[ -n "$digest" ]]; then
            printf '%s\n' "$digest"
            return 0
        fi
        if (( attempt < 3 )); then
            sleep $((attempt * 2))
        fi
    done
    return 1
}

# Check once whether the Dockerfile on main already pins the newest base digest.
base_fixed=0
base_line="$(
    sed -nE 's/^FROM[[:space:]]+([^@[:space:]]+)@(sha256:[0-9a-f]+)[[:space:]]+AS[[:space:]]+base[[:space:]]*$/\1 \2/p' \
        Dockerfile | head -n1
)"
if [[ -n "$base_line" ]]; then
    read -r base_ref pinned_digest <<<"$base_line"
    newest_digest="$(inspect_digest "$base_ref" || true)"
    if [[ -n "$newest_digest" && "$pinned_digest" == "$newest_digest" ]]; then
        log "Dockerfile already pins the newest $base_ref ($pinned_digest)."
        base_fixed=1
    fi
fi

version="$(project_version)"
# 1.2.3 -> 1.2, 1.2.3rc1 -> 1.2
minor="${version%.*}"

tags=(latest "$minor")
# Match PEP 440 prereleases to the semver tag published by scripts/release/plan.sh.
if [[ "$version" =~ ^([0-9]+\.[0-9]+\.[0-9]+)(a|b|rc)([0-9]+)$ ]]; then
    base="${BASH_REMATCH[1]}"
    number="${BASH_REMATCH[3]}"
    case "${BASH_REMATCH[2]}" in
        a)  tags+=("${base}-alpha.${number}") ;;
        b)  tags+=("${base}-beta.${number}") ;;
        rc) tags+=("${base}-rc.${number}") ;;
    esac
fi

status=0
seen=" "

for tag in "${tags[@]}"; do
    ref="$PUBLISHED_IMAGE:$tag"

    digest="$(inspect_digest "$ref" || true)"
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