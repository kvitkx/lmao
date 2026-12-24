#!/usr/bin/env bash
# Remove generated reports and caches.
# With --volumes also remove containers and Compose volumes (prod history and
# the saved connection!).
# The models volume `ollama` is external: Compose never removes it.
set -Eeuo pipefail
# shellcheck source=../lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/../lib.sh"

remove_volumes=0
assume_yes=0

for arg in "$@"; do
    case "$arg" in
        --volumes) remove_volumes=1 ;;
        --yes|-y) assume_yes=1 ;;
        *) die "Usage: clean.sh [--volumes] [--yes|-y]" ;;
    esac
done

if [[ "$remove_volumes" == 1 ]]; then
    warn "Removing containers and Compose volumes, including prod evaluation history and the saved providers and keys."
    log "Preserved: the external Ollama volume (models) and ./data (dev history and providers)."

    if [[ "$assume_yes" != 1 ]]; then
        if [[ ! -t 0 ]]; then
            die "Refusing to reset volumes without confirmation. Pass --yes (or make reset YES=1)."
        fi
        log "Tip: run 'make backup' first if you want to keep prod data."
        read -r -p "Type 'yes' to continue: " answer
        if [[ "$answer" != "yes" ]]; then
            log "Aborted."
            exit 0
        fi
    fi

    for env in dev prod; do
        docker compose \
            -f compose.yaml \
            -f "compose.${env}.yaml" \
            down -v --remove-orphans
    done
fi

log "Removing reports and caches"

find . \
    -path ./.git -prune -o \
    -path ./.venv -prune -o \
    -type d \( \
        -name __pycache__ -o \
        -name .pytest_cache -o \
        -name .ruff_cache \
    \) -prune -exec rm -rf {} +

rm -rf -- htmlcov reports
rm -f -- .coverage .coverage.* coverage.xml