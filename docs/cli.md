# LMAO Headless CLI (`cli.py`)

Use `cli.py` to run evaluations, resume stopped runs, validate projects, and export reports without the web server.

In scripts and CI, call `cli.py` directly. `make` changes non-zero exit codes to `2`.

```bash
uv run --locked python cli.py run --input bench.jsonl -f json,pdf,sqlite --out-dir out/
uv run --locked python cli.py resume <run_id> -f json,pdf --out-dir out/
uv run --locked python cli.py export <run_id> -f markdown --out-dir - >> "$GITHUB_STEP_SUMMARY"
uv run --locked python cli.py validate bench.jsonl
```

## Subcommands

### `run`
Start a new evaluation run.

```text
run --input <project.jsonl> [options]
```

### `resume`
Continue a stopped or crashed run from its SQLite project snapshot.

```text
resume <run_id|path.sqlite> [--retry-errors] [options]
```

- `--retry-errors`: reset `generation_error` and `judge_error` cells before the run continues.
- `--skip-review` (`run` and `resume`): skip the blind human sample and finish the run.
- Pass `--allow-cloud` again if the run uses cloud providers.

### `export`
Create reports from a saved run. This command does not acquire `runner.lock` and does not call models.

```text
export <run_id|path.sqlite> -f <formats> [--out-dir DIR|-] [--data-dir DIR] [--theme light|dark]
```

- `--out-dir -` accepts only one text format: `json`, `jsonl`, `csv`, or `markdown`.
- `pdf` and `sqlite` cannot write to `stdout`. They return exit code `2`.

### `validate`
Check project syntax, provider definitions, environment variables, and cloud policy. This command does not acquire `runner.lock` and does not access the network.

```text
validate <project.jsonl> [--data-dir DIR] [--allow-cloud]
```

## Common Options

- `-f`, `--format`: comma-separated list of formats: `json`, `jsonl`, `csv`, `markdown`, `pdf`, `sqlite`. Default for `run` and `resume`: `json,sqlite`. Default for `export`: `json`. The `markdown` format writes a `.md` file.
- `--out-dir`: output directory for generated files. Default: `.`.
- `--data-dir`: directory for run history and `runner.lock`. Precedence: `--data-dir` > `LMAO_DATA_DIR` > `data`.
- `--theme`: PDF theme (`light` or `dark`). Default: `light`.
- `--progress`: progress mode on `stderr`: `auto` (default), `live`, `text`, `jsonl`, or `none`.
- `-q`: alias for `--progress none`. Errors still print to `stderr`.
- `--allow-cloud`: allow cloud or remote API providers without a prompt.

## Exit Codes

| Code | Meaning |
| --- | --- |
| `0` | Success (item errors, if any, are saved in the report). |
| `1` | Runtime or export error. |
| `2` | Usage, validation, or missing `--allow-cloud` error. |
| `3` | Stopped by `SIGINT`, `SIGTERM`, or `SIGBREAK`. Run state is `stopped`. |
| `4` | Lock busy. Another runner holds `<data-dir>/runner.lock`. |
| `5` | Reserved for future `diff` gate. |

## Output Contract

- **`stdout`**: prints one JSON line, except for `--help` and `export --out-dir -` with one text format.
- **`stderr`**: prints progress (`live`, `text`, or `v:1` JSONL with 15 s heartbeats) and human-readable errors.

## Event Schema (`v:1`)

```json
{"v":1,"seq":42,"ts":"2026-12-24T01:25:19.123Z","run_id":"...","type":"cell","model":"m","question":"q1","state":"graded"}
```

- Cell states: `planned`, `answering`, `answer_ready`, `grading`, `graded`, `gen_error`, `judge_error`, `stopped`.
- Saved in SQLite `events` table: `run_started`, `cell`, `model_load`, `model_unload`, `warning`, `cancel_requested`, `run_completed`, `run_stopped`, `run_failed`, `run_awaiting_review`.
- Not saved in SQLite: `task_progress`, `heartbeat`.

## Project File (format 2)

The judge writes missing references and the summary only when a `judging` record asks for it. Each field names the judge that does the work. Leave a field out to turn that work off.

A file can have several `judge` records, each with its own `id`. Every judge grades every answer. The score of an answer is the mean of the successful grades. The answer is marked when two scores are 20 or more apart. A file without a `judge` record only measures speed. The web setup form takes one judge.

```json
{"type": "lmao", "format": 2}
{"type": "judge", "id": "judge", "provider": "local", "model": "..."}
{"type": "judging", "reference": "judge", "summary": "judge"}
```

### Blind human sample

A `human` record asks for a control sample that a person grades without seeing model names.

```json
{"type": "human", "percent": 10, "mode": "override"}
```

- `percent` is the share of the questions, rounded up to whole questions. Every candidate is sampled on the same questions.
- `mode` is `override` (the default: the human score replaces the judges) or `equal_judge` (it counts as one more judge).

After the answers and the judge grades, the run ends with the status `awaiting_review` and exit code `0`. The summary is written after the review. Grade the answers in the web API (`/api/results/<id>/review`) and resume the run, or pass `--skip-review`.

## Report Schema (`lmao.report/1`)

An export selection (web UI or API) also limits this report. Models and questions outside the selection are absent. The keys of an excluded part stay, with a `null` or empty value.

Each answer has its final `score` and a `disagreement` flag. `judgments` lists every grade, with `kind` `llm` or `human`. In JSONL, each grade is a `grade` record and the final score is a `verdict` record. In CSV, each judge has the columns `<id>_model`, `<id>_score` and `<id>_comment`. Leaving out a judge never changes the final score.

```json
{
  "schema": "lmao.report/1",
  "run": {"id": "...", "status": "completed", "project": "...", "started_at": "...", "finished_at": "...", "hosts": ["gpu-box"]},
  "models": [{"label": "A", "model": "...", "provider": "...", "summary": {"median": 84, "mean": 81.7, "n": 10, "errors": 0}}],
  "items": [{"id": "q1", "prompt": "...", "reference": "...", "answers": [{"label": "A", "model": "...", "text": "...", "latency_ms": 812, "tokens": 341, "tok_s": 42.3, "state": "graded", "judgments": [{"judge": "...", "score": 84, "rationale": "..."}]}]}]
}
```

## Platform Notes

### Docker
`make up-cli` mounts `$(CURDIR)` at `/work`, runs as your host `uid:gid`, and sets `LMAO_DATA_DIR=/work/data`.
`make up` uses a named Docker volume. The two commands do not share `runner.lock` unless they use the same data directory.

### Windows
`TerminateProcess` cannot be caught. Only `Ctrl+C` and `Ctrl+Break` trigger a graceful stop (exit code `3`).

## Changes from Previous CLI / Make Targets

- `make run` is now `make run-gui`.
- Export format `md` is now `markdown`.
- Export format `json` (`lmao.report/1`) is new.