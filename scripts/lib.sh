# shellcheck shell=bash
# Shared helpers for all scripts. Source it, do not execute it.
# Scripts are started by make, which exports their configuration
# as environment variables.
#
# Sourcing installs the EXIT, INT and TERM traps. Register cleanup
# with `on_exit FUNCTION` instead of setting traps in a script.

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT" || exit 1


# ---------- Output ----------

in_ci() {
    [[ -n "${GITHUB_ACTIONS:-}" ]]
}

# ci_format IN_CI LOCAL: print the first value in GitHub Actions, the second locally.
ci_format() {
    if in_ci; then
        printf '%s' "$1"
    else
        printf '%s' "$2"
    fi
}

log() {
    printf '==> %s\n' "$*" >&2
}

warn() {
    if in_ci; then
        printf '::warning::%s\n' "$*" >&2
    else
        printf 'WARNING: %s\n' "$*" >&2
    fi
}

die() {
    if in_ci; then
        printf '::error::%s\n' "$*" >&2
    else
        printf 'ERROR: %s\n' "$*" >&2
    fi
    exit 1
}

# retry ATTEMPTS BASE_DELAY COMMAND...: run a command with linear backoff.
retry() {
    local attempts="$1"
    local delay="$2"
    shift 2
    local attempt=1
    while true; do
        if "$@"; then
            return 0
        fi
        if (( attempt >= attempts )); then
            return 1
        fi
        warn "Attempt ${attempt}/${attempts} failed for: $*; retrying in $((attempt * delay))s..."
        sleep "$((attempt * delay))"
        attempt=$((attempt + 1))
    done
}

# Fail early with a clear message when a script is run outside make.
require_env() {
    local name
    for name in "$@"; do
        [[ -n "${!name:-}" ]] || die "$name is not set. Run this through make."
    done
}

# GitHub token for online audits, printed to stdout: GH_TOKEN from the
# environment (GitHub Actions), otherwise the gh login. It is never exported
# here: the caller hands it to the one command that needs it, for example
# `token="$(gh_token)"` and then `GH_TOKEN="$token" docker_tool --env GH_TOKEN ...`.
gh_token() {
    local token="${GH_TOKEN:-}"
    if [[ -z "$token" ]] && command -v gh >/dev/null 2>&1; then
        token="$(gh auth token 2>/dev/null || true)"
    fi
    [[ -n "$token" ]] \
        || die "No GitHub token: run 'gh auth login' or set GH_TOKEN."
    printf '%s' "$token"
}


# ---------- Exit hooks ----------

_exit_hooks=()

# on_exit FUNCTION: call FUNCTION with the exit status when the script exits.
# Hooks run in reverse order of registration; a failing hook is ignored.
on_exit() {
    _exit_hooks+=("$1")
}

# shellcheck disable=SC2317,SC2329
_run_exit_hooks() {
    local status=$?
    local i
    trap - EXIT
    for (( i = ${#_exit_hooks[@]} - 1; i >= 0; i-- )); do
        "${_exit_hooks[i]}" "$status" || true
    done
    exit "$status"
}

trap _run_exit_hooks EXIT
trap 'exit 130' INT
trap 'exit 143' TERM


# ---------- Project ----------

project_version() {
    local version
    version="$(sed -nE 's/^version[[:space:]]*=[[:space:]]*"([^"]+)".*/\1/p' pyproject.toml)"
    [[ -n "$version" ]] || die "Cannot find version in pyproject.toml."
    printf '%s\n' "$version"
}

# Run a one-off command in the dev service as the current user, without
# starting anything else: dev_run [RUN OPTIONS] SERVICE COMMAND...
dev_run() {
    docker compose -f compose.yaml -f compose.dev.yaml \
        run --rm --no-deps --build \
        --user "$(id -u):$(id -g)" \
        "$@"
}

# Run a tool container with the repository mounted read-only.
docker_tool() {
    docker run --rm \
        --volume "$REPO_ROOT:/repo:ro" \
        --workdir /repo \
        "$@"
}


# ---------- Tables ----------

# count_rows FILE: the number of lines in FILE. The arithmetic strips the
# padding that BSD wc (macOS) adds.
count_rows() {
    local lines
    lines="$(wc -l < "$1")"
    echo "$((lines))"
}

# markdown_table FILE HEADER...: a Markdown table of a tab-separated FILE.
# One header per column; an empty cell is shown as a dash.
markdown_table() {
    local file="$1" header
    shift
    printf '|'
    for header in "$@"; do
        printf ' %s |' "$header"
    done
    printf '\n|'
    for header in "$@"; do
        printf '%s' '---|'
    done
    printf '\n'
    awk -F'\t' '{
        line = "|"
        for (i = 1; i <= NF; i++) line = line " " ($i == "" ? "–" : $i) " |"
        print line
    }' "$file"
}


# ---------- Check report ----------
# `scripts/ci/report.sh begin` opens a report by creating $REPORT_DIR/rows and
# $REPORT_DIR/details. While it is open, every script that sources lib.sh writes
# its own temp files on exit (safe under `make -j`, works with any label);
# `report.sh render` sorts and merges them into one table.

REPORT_DIR="${REPORT_DIR:-$REPO_ROOT/reports}"
_report_label="$(basename "$0" .sh)"
_report_start=$SECONDS

report_open() {
    [[ -d "$REPORT_DIR/rows" ]]
}

# report_label TEXT: the name of this check in the report ("" = do not record).
report_label() {
    _report_label="$1"
}

# Write Markdown from stdin to its own details file. Dropped when no report is open.
report_details() {
    if report_open; then
        local file
        mkdir -p "$REPORT_DIR/details"
        file="$(mktemp "$REPORT_DIR/details/detail.XXXXXX")"
        cat > "$file"
    else
        cat > /dev/null
    fi
}

# shellcheck disable=SC2317,SC2329
_record_check() {
    if [[ -z "$_report_label" ]] || ! report_open; then
        return 0
    fi
    local file
    file="$(mktemp "$REPORT_DIR/rows/row.XXXXXX")"
    printf '%s\t%s\t%s\n' "$_report_label" "$1" "$((SECONDS - _report_start))" > "$file"
}

# Registered first, so it runs last: the duration includes the cleanup.
on_exit _record_check