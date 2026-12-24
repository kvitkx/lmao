#!/usr/bin/env bash
# Back up the prod app_data volume (SQLite history, settings, saved keys).
set -Eeuo pipefail
# shellcheck source=../lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/../lib.sh"

out_path="${1:-backups/lmao-$(date -u +%Y%m%dT%H%M%SZ).tar.gz}"
volume_name="lmao-prod_app_data"

docker volume inspect "$volume_name" >/dev/null 2>&1 \
    || die "Docker volume '$volume_name' not found. Nothing to back up."

mkdir -p "$(dirname "$out_path")"

# Use the app image (stdlib sqlite3 + tarfile) instead of pulling an extra helper image.
# SQLite online backup produces consistent snapshots even while WAL files are active.
docker compose -f compose.yaml -f compose.prod.yaml \
    run --rm --no-deps -T --entrypoint python3 \
    app -c '
import pathlib, shutil, sqlite3, sys, tarfile, tempfile

src = pathlib.Path("/app/data")
with tempfile.TemporaryDirectory() as tmp:
    stage = pathlib.Path(tmp) / "data"
    stage.mkdir()
    for item in src.rglob("*"):
        if not item.is_file():
            continue
        rel = item.relative_to(src)
        if rel.name.endswith(("-wal", "-shm", "-journal")):
            continue
        dest = stage / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        if rel.suffix == ".sqlite":
            with sqlite3.connect(item) as s_conn, sqlite3.connect(dest) as d_conn:
                s_conn.backup(d_conn)
        else:
            shutil.copy2(item, dest)
    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|gz") as tar:
        tar.add(stage, arcname=".")
' > "$out_path"

chmod 600 "$out_path"
log "Backup saved to $out_path"
