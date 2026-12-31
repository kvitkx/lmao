# Operations

Runbook for backups, recovery, host migration, and logging.

## Backups and disaster recovery

`make backup` and `make restore` use only the production `app_data` volume (`lmao-prod_app_data`). These commands do not include development data or downloaded models.

Create a backup:

```bash
make backup
# Optional output path: make backup OUT=backups/pre-upgrade.tar.gz
```

`backup.sh` creates an online SQLite snapshot and packs the settings and `secrets.json` into `backups/lmao-<UTC>.tar.gz`.

Restore the backup:

```bash
make restore FILE=backups/lmao-<UTC>.tar.gz
# Non-interactive: make restore FILE=backups/lmao-<UTC>.tar.gz YES=1
```

`restore.sh` validates the archive and replaces the `lmao-prod_app_data` volume.

After you restore the backup, verify the system with:

```bash
curl -sf http://127.0.0.1:2866/health
```

Open the UI. Confirm that your run history and provider settings load.

## Cross-host migration

1. On the old host, run `make backup`.
2. Copy the archive to the new host over SSH (`scp`).
3. On the new host, restore the app data:
   ```bash
   make restore FILE=backups/lmao-<UTC>.tar.gz
   ```
4. Move the models:
   - **Ollama:** pull the models again with `make pull`.
   - **llama.cpp:** copy the directory that `MODELS_DIR` references. It is mounted read-only at `/models`.
5. Start the stack with `make up RUNTIME=...`.
6. Verify the health endpoint:
   ```bash
   curl -sf http://127.0.0.1:2866/health
   ```

## Resource usage

Check actual consumption during a run with:

```bash
docker stats
```

Model memory and disk needs depend on the model and its quantization. Choose your hardware based on the models you want to test.

## Host label

Each run records the machine that made its model calls. You can then compare runs from different machines. The label is the network name of the machine. A container has a random name, so set your own:

```bash
LMAO_HOST_LABEL=gpu-box make up
```

A run file and an export with run metadata show this label.

## Logging

Logs go to `stderr`. Read them with `make logs`.

The default log format is plain text. To emit single-line JSON logs instead, set `LMAO_LOG_FORMAT=json`:

```bash
LMAO_LOG_FORMAT=json make up
```

In production, Gunicorn does not log successful `/health` (`2xx`) and `/static/` (`2xx` or `3xx`) requests. Gunicorn logs `4xx` and `5xx` requests.

Query strings, referrers, user agents, secrets, and prompt/answer bodies are never logged.