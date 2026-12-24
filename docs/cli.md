# LMAO Headless CLI (`cli.py`)

Run evaluations, resume stopped runs, validate projects, and export reports
without starting the Flask web server.

For scripts, CI, Ansible, and automation, invoke `cli.py` directly so exit
codes are preserved verbatim (`make` converts non-zero exit codes to `2`):

```bash
uv run --locked python cli.py run --input bench.jsonl -f json,pdf,sqlite --out-dir out/
uv run --locked python cli.py resume <run_id> -f json,pdf --out-dir out/
uv run --locked python cli.py export <run_id> -f markdown --out-dir - >> "$GITHUB_STEP_SUMMARY"
uv run --locked python cli.py validate bench.jsonl
```

## Subcommands & Flags

- `run --input <project.jsonl>`: start a new evaluation run.
- `resume <run_id|path.sqlite> [--retry-errors]`: continue a stopped/crashed
  run from its stored SQLite project snapshot. Re-applies `--allow-cloud`.
- `export <run_id|path.sqlite> -f <formats> [--out-dir DIR|-] [--theme light|dark]`:
  render reports without taking `runner.lock` or calling models.
- `validate <project.jsonl> [--allow-cloud]`: check schema, registry/env keys,
  and cloud policy without taking a lock or touching the network.

Formats (`-f` / `--format`): `json`, `jsonl`, `csv`, `markdown`, `pdf`, `sqlite`.
Use `markdown` everywhere (file extension is `.md`).

Data directory precedence: `--data-dir` > `LMAO_DATA_DIR` > `data`.

Progress modes (`--progress`): `auto` (default), `live`, `text`, `jsonl`, `none`
(`-q` is an alias for `--progress none`).

## Exit Codes

| Code | Meaning |
| --- | --- |
| `0` | Completed (partial item errors are recorded in the report) |
| `1` | Runtime or export error |
| `2` | Usage, validation, or missing `--allow-cloud` error |
| `3` | Cancelled by `SIGINT` / `SIGTERM` / `SIGBREAK` (saved as `stopped`) |
| `4` | Lock busy (`<data-dir>/runner.lock` held by another runner) |
| `5` | Reserved for future `diff` gate |

## Output Contract

- **stdout:** always exactly one JSON line (except `--help` and
  `export --out-dir -` with a single text format).
- **stderr:** progress (`live` ANSI matrix, single-line `text`, or versioned
  `v:1` JSONL with 15 s heartbeats) and human-readable errors.

## Event Schema (`v:1`)

```json
{"v":1,"seq":42,"ts":"2026-12-24T01:25:19.123Z","run_id":"...","type":"cell","model":"m","question":"q1","state":"graded"}
```

Cell states: `planned`, `answering`, `answer_ready`, `grading`, `graded`,
`gen_error`, `judge_error`, `stopped`.

Persistent events (stored in the SQLite `events` table): `run_started`, `cell`,
`model_load`, `model_unload`, `warning`, `cancel_requested`, `run_completed`,
`run_stopped`, `run_failed`. Ephemeral: `task_progress`, `heartbeat`.

## Report Schema (`lmao.report/1`)

```json
{
  "schema": "lmao.report/1",
  "run": {"id": "...", "status": "completed", "project": "...", "started_at": "...", "finished_at": "..."},
  "models": [{"label": "A", "model": "...", "provider": "...", "summary": {"median": 84, "mean": 81.7, "n": 10, "errors": 0}}],
  "items": [{"id": "q1", "prompt": "...", "reference": "...", "answers": [{"label": "A", "model": "...", "text": "...", "latency_ms": 812, "tokens": 341, "tok_s": 42.3, "state": "graded", "judgments": [{"judge": "...", "score": 84, "rationale": "..."}]}]}]
}
```

## Docker Note

`make cli-docker` mounts `$(CURDIR)` at `/work`, runs as your host `uid:gid`,
and sets `LMAO_DATA_DIR=/work/data`. The web container (`make up`) uses its own
named volume, so its `runner.lock` is not shared with `cli-docker` unless both
point to the same data directory.

On Windows, `TerminateProcess` cannot be intercepted; only Ctrl+C and
Ctrl+Break trigger graceful cancellation (`exit 3`).

## Breaking Changes in `3.4.0`

- `make run` renamed to `make web`.
- `HISTORY_DIR` removed from `core/checkpoint.py` and `core/evaluator.py`.
- `resolve_clients` moved from `api/clients.py` to `core/registry.py` with `ResolvePolicy`.
- Export format renamed from `md` to `markdown`, and `json` (`lmao.report/1`) added.
