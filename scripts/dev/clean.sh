#!/usr/bin/env bash
# Remove generated reports and caches.
# With --volumes also remove containers and Compose volumes (prod history and
# the saved connection!).
# The models volume `ollama` is external: Compose never removes it.
set -Eeuo pipefail
# shellcheck source=../lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/../lib.sh"

remove_volumes=0

case "${1:-}" in
    "") ;;
    --volumes) remove_volumes=1 ;;
    *) die "Usage: clean.sh [--volumes]" ;;
esac

if [[ "$remove_volumes" == 1 ]]; then
    warn "Removing containers and Compose volumes, including prod evaluation history and the saved providers and keys."
    log "Preserved: the external Ollama volume (models) and ./data (dev history and providers)."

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