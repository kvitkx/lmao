#!/usr/bin/env bash
# Restore the prod app_data volume from a backup archive created by backup.sh.
set -Eeuo pipefail
# shellcheck source=../lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/../lib.sh"

assume_yes=0
archive=""

for arg in "$@"; do
    case "$arg" in
        --yes|-y) assume_yes=1 ;;
        -*) die "Usage: restore.sh [--yes|-y] <backup.tar.gz>" ;;
        *)
            [[ -z "$archive" ]] || die "Usage: restore.sh [--yes|-y] <backup.tar.gz>"
            archive="$arg"
            ;;
    esac
done

[[ -n "$archive" ]] || die "Usage: restore.sh [--yes|-y] <backup.tar.gz>"
[[ -f "$archive" ]] || die "Backup file not found: $archive"
tar -tzf "$archive" >/dev/null 2>&1 || die "Invalid gzip tar archive: $archive"

if [[ "$assume_yes" != 1 ]]; then
    warn "This replaces all data in prod app_data (history, providers, keys) with '$archive'."
    if [[ ! -t 0 ]]; then
        die "Refusing to restore without confirmation. Pass --yes (or make restore FILE=... YES=1)."
    fi
    read -r -p "Type 'yes' to continue: " answer
    if [[ "$answer" != "yes" ]]; then
        log "Aborted."
        exit 0
    fi
fi

compose=(docker compose -f compose.yaml -f compose.prod.yaml)
"${compose[@]}" stop app >/dev/null 2>&1 || true

# Extract and validate into a temporary directory before clearing /app/data so
# a corrupt or unsafe archive never leaves the volume empty.
"${compose[@]}" run --rm --no-deps -T --entrypoint python3 \
    app -c '
import pathlib, shutil, sys, tarfile, tempfile

dst = pathlib.Path("/app/data")
with tempfile.TemporaryDirectory() as tmp:
    stage = pathlib.Path(tmp) / "stage"
    stage.mkdir()
    with tarfile.open(fileobj=sys.stdin.buffer, mode="r|gz") as tar:
        tar.extractall(stage, filter="data")
    for child in dst.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()
    for item in stage.iterdir():
        shutil.move(str(item), str(dst / item.name))
' < "$archive"

log "Restored $archive into lmao-prod_app_data. Run 'make up' to start the app."
