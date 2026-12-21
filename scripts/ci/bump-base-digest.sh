#!/usr/bin/env bash
# Open or update a pull request bumping the Dockerfile base image digest when
# scan-published fails and the registry already has a newer digest for the
# pinned tag.
#
# Runs from security.yml on main only after scan-published fails, bridging the
# gap between Dependabot's weekly runtime schedule and daily security scans.
# Skips (exit 0) when:
#   - Dockerfile already pins the newest digest for FROM ... AS base;
#   - the registry digest cannot be inspected;
#   - an open PR on chore/bump-base-digest already targets that digest.
#
# DRY_RUN=1 logs the decision without pushing or opening a pull request.
#
# Uses MAINTENANCE_TOKEN for the same reason as auto-bump.sh: a PR created with
# GITHUB_TOKEN never starts its required checks.
set -Eeuo pipefail
# shellcheck source=../lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/../lib.sh"

BRANCH="chore/bump-base-digest"

skip() {
    log "Base digest bump skipped: $*."
    exit 0
}

# parse_base_line DOCKERFILE: prints "<ref> <digest>" for `FROM ...@... AS base`.
parse_base_line() {
    sed -nE 's/^FROM[[:space:]]+([^@[:space:]]+)@(sha256:[0-9a-f]+)[[:space:]]+AS[[:space:]]+base[[:space:]]*$/\1 \2/p' \
        "$1" | head -n1
}

# update_dockerfile_digest DOCKERFILE REF OLD_DIGEST NEW_DIGEST
# Rewrites the pinned digest without GNU/BSD `sed -i` differences.
update_dockerfile_digest() {
    local file="$1" ref="$2" old_digest="$3" new_digest="$4" tmp
    tmp="$(mktemp "${TMPDIR:-/tmp}/dockerfile.XXXXXX")"
    awk -v old="${ref}@${old_digest}" -v new="${ref}@${new_digest}" '
        !done && $1 == "FROM" && $2 == old && $3 == "AS" && $4 == "base" {
            sub(old, new)
            done = 1
        }
        { print }
        END { if (!done) exit 1 }
    ' "$file" > "$tmp" || {
        rm -f -- "$tmp"
        die "Could not update ${ref}@${old_digest} to ${ref}@${new_digest} in $file."
    }
    mv -- "$tmp" "$file"
}

main() {
    require_env GH_TOKEN GITHUB_REPOSITORY

    local base_line base_ref pinned_digest newest_digest
    base_line="$(parse_base_line Dockerfile)"
    [[ -n "$base_line" ]] || die "Cannot parse FROM ...@... AS base from Dockerfile."
    read -r base_ref pinned_digest <<<"$base_line"

    newest_digest="$(docker buildx imagetools inspect "$base_ref" --format '{{.Manifest.Digest}}' 2>/dev/null || true)"
    [[ -n "$newest_digest" ]] || skip "cannot inspect newest digest for $base_ref"
    [[ "$pinned_digest" != "$newest_digest" ]] \
        || skip "Dockerfile already pins the newest $base_ref ($pinned_digest)"

    log "Newer digest available for $base_ref: $pinned_digest -> $newest_digest"

    # A PR created with GITHUB_TOKEN never runs its required checks.
    local actor
    actor="$(gh api user --jq .login 2>/dev/null || true)"
    [[ -n "$actor" && "$actor" != "github-actions[bot]" ]] \
        || die "MAINTENANCE_TOKEN is not in effect (actor: ${actor:-none}). Set the secret (docs/MAINTENANCE.md): a PR created with GITHUB_TOKEN would hang on its required checks."

    local existing_pr existing_body
    existing_pr="$(gh pr list --repo "$GITHUB_REPOSITORY" --state open --head "$BRANCH" \
        --json number,body --jq 'if length == 0 then "" else "\(.[0].number)" end')"
    if [[ -n "$existing_pr" ]]; then
        existing_body="$(gh pr view "$existing_pr" --repo "$GITHUB_REPOSITORY" --json body --jq '.body')"
        if [[ "$existing_body" == *"$newest_digest"* ]]; then
            skip "PR #$existing_pr already targets $newest_digest"
        fi
    fi

    if [[ "${DRY_RUN:-}" == 1 ]]; then
        log "Dry run: would bump $base_ref to $newest_digest on $BRANCH."
        exit 0
    fi

    local title body
    title="chore(deps): bump ${base_ref} digest"
    # shellcheck disable=SC2016  # literal Markdown backticks
    body="$(printf '## Summary\n\nBump `%s` in `Dockerfile` after `scan-published` failed on `main`.\n\n- Old digest: `%s`\n- New digest: `%s`\n\nOpened automatically by `security.yml` (`scripts/ci/bump-base-digest.sh`).\n' \
        "$base_ref" "$pinned_digest" "$newest_digest")"

    # shellcheck disable=SC2016  # the helper must expand GH_TOKEN at query time
    git config --local credential.helper \
        '!f() { echo "username=x-access-token"; echo "password=${GH_TOKEN}"; }; f'

    git checkout -B "$BRANCH"
    update_dockerfile_digest Dockerfile "$base_ref" "$pinned_digest" "$newest_digest"
    git add Dockerfile
    git commit -m "$title"
    git fetch --no-tags --depth=1 origin "+refs/heads/$BRANCH:refs/remotes/origin/$BRANCH" 2>/dev/null || true
    git push --force-with-lease origin "HEAD:$BRANCH"

    if [[ -n "$existing_pr" ]]; then
        gh pr edit "$existing_pr" --repo "$GITHUB_REPOSITORY" --title "$title" --body "$body"
        log "Updated PR #$existing_pr for $base_ref ($newest_digest)."
    else
        gh pr create --repo "$GITHUB_REPOSITORY" --base main --head "$BRANCH" \
            --title "$title" --body "$body"
        log "Opened PR for $base_ref ($newest_digest)."
    fi
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    main
fi
