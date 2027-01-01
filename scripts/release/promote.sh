#!/usr/bin/env bash
# Combine verified per-architecture image digests into a single OCI multi-arch
# index, publish it to every release tag, and verify all tags share the index digest.
# IMAGE_SOURCES: newline-separated image@digest references (one per platform).
# IMAGE_TAGS: newline-separated list from docker/metadata-action.
# INDEX_DIGEST_FILE (optional): file to write the resulting index digest to.
set -Eeuo pipefail
# shellcheck source=../lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/../lib.sh"

require_env IMAGE_SOURCES IMAGE_TAGS

sources=()
while IFS= read -r src; do
    if [[ -n "$src" ]]; then
        sources+=("$src")
    fi
done <<< "$IMAGE_SOURCES"
[[ ${#sources[@]} -gt 0 ]] || die "No source images provided."

tag_args=()
tags=()
while IFS= read -r tag; do
    if [[ -n "$tag" ]]; then
        tag_args+=(--tag "$tag")
        tags+=("$tag")
    fi
done <<< "$IMAGE_TAGS"
[[ ${#tags[@]} -gt 0 ]] || die "No release tags provided."

retry 5 3 docker buildx imagetools create "${tag_args[@]}" "${sources[@]}"

index_digest="$(retry 5 3 docker buildx imagetools inspect "${tags[0]}" | awk '/^Digest:/{print $2; exit}')"
[[ "$index_digest" =~ ^sha256:[0-9a-f]{64}$ ]] \
    || die "${tags[0]} resolved to invalid digest '${index_digest:-nothing}'."

for tag in "${tags[@]}"; do
    got="$(retry 5 3 docker buildx imagetools inspect "$tag" | awk '/^Digest:/{print $2; exit}')"
    [[ "$got" == "$index_digest" ]] \
        || die "$tag resolves to ${got:-nothing}, expected $index_digest."
    log "$tag -> $got"
done

if [[ -n "${INDEX_DIGEST_FILE:-}" ]]; then
    printf '%s\n' "$index_digest" > "$INDEX_DIGEST_FILE"
fi
