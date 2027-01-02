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

## Compatibility

`lmao` tests standalone provider runtimes against its real client contract (`get_version`, model listing, sizes, JSON schema output, streaming, metadata, and unload).

| Provider | Supported | Verified versions | Requirements |
| --- | --- | --- | --- |
| Ollama | `0.18.0+` | `0.18.0`, `0.40.25` | Standalone server with `/api/tags`, `/api/ps`, `/api/version`, and `/api/generate` |
| llama.cpp | `1.1.0+` | `server-v1.1.0` (`b12774`), `server-v1.2.0` (`b13368`) | Router mode: `--models-dir`, `--no-models-autoload`, `--models-max 1` |

- `ghcr.io/ggml-org/llama.cpp:server-v1.0.0` is not published in GHCR, so `1.1.0` is the verified lower bound.
- Older Ollama releases (`0.5.0+` for JSON schema, `0.9.0+` for `think`) are not tested in this matrix.

## Resource usage

Measured on the production `app` container (`compose.prod.yaml`) across 287 one-second `docker stats` samples during startup, evaluation, and PDF export:

| Metric | Min | Avg | Max | cgroup peak |
| --- | --- | --- | --- | --- |
| CPU | `0.01%` | `0.82%` | `36.72%` | — |
| RAM | `41.32 MiB` | `78.52 MiB` | `104.20 MiB` | `145.7 MiB` |
| PIDs | `5` | — | `9` | — |

`OOMKilled` was `false`. The default production limits in `compose.prod.yaml` are `mem_limit: 512m` (~3.5× above the measured peak) and `cpus: 1.0`. Override them with `LMAO_APP_MEM_LIMIT` and `LMAO_APP_CPUS`.

Check actual consumption during a run with:

```bash
docker stats
```

Model memory and disk needs depend on the model and its quantization. Choose your hardware based on the models you want to test.

## Logging

Logs go to `stderr`. Read them with `make logs`.

The default log format is plain text. To emit single-line JSON logs instead, set `LMAO_LOG_FORMAT=json`:

```bash
LMAO_LOG_FORMAT=json make up
```

In production, Gunicorn does not log successful `/health` (`2xx`) and `/static/` (`2xx` or `3xx`) requests. Gunicorn logs `4xx` and `5xx` requests.

Query strings, referrers, user agents, secrets, and prompt/answer bodies are never logged.

## Mounted secrets

Set `LMAO_SECRETS_DIR` to read provider API keys from files instead of `data/secrets.json` or environment variables.

Name each file after the provider environment variable, for example `LMAO_SECRET_OPENAI`.

`lmao` resolves each provider key in this order:

1. `LMAO_SECRET_<ID>` environment variable (`source: "env"`).
2. `<LMAO_SECRETS_DIR>/LMAO_SECRET_<ID>` file (`source: "secrets_dir"`).
3. `data/secrets.json` (`source: "file"`).

If `LMAO_SECRETS_DIR` is unset, behavior does not change. If `LMAO_SECRETS_DIR` is set but missing or unreadable, resolution fails. If the directory is readable and a provider file is absent, `lmao` falls back to `data/secrets.json`. If a provider file is empty, oversized, unreadable, or contains characters outside visible ASCII (after one optional trailing LF or CRLF), resolution fails with `SecretError`.

Do not run `auth.env` lookups against `LMAO_SECRETS_DIR`. Project files with `auth.env` read strictly from the process environment.

### Platform setups

- **Docker / Compose:** mount secrets and set `LMAO_SECRETS_DIR=/run/secrets`.
- **Kubernetes:** mount a Secret volume and point `LMAO_SECRETS_DIR` to the mount path. Do not use `subPath` mounts because Kubernetes does not update them after rotation.
- **systemd:** use `LoadCredential=` with `Environment=LMAO_SECRETS_DIR=%d`.
- **HashiCorp Vault / OpenBao:** run Vault Agent or OpenBao Agent to render `LMAO_SECRET_<ID>` files into `LMAO_SECRETS_DIR`. The agent handles login, token renewal, and rotation.

### Key rotation

`lmao` reads a key from `LMAO_SECRETS_DIR` when it builds a provider client (at the start of a run or during a UI check). Active runs keep the client key in memory. During rotation, keep the old key valid until active runs finish.
