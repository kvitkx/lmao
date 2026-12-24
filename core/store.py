"""The store of one run: one self-contained SQLite file, `<id>.sqlite`.

The file holds what to run (the project, as the text of a project file, see
`core.project`) and what happened. The database is written by one process: one
connection behind one lock, WAL mode, one transaction per write. Readers (the
web UI, a status command) open their own read-only connection.

Results are rows that are only ever added, never changed: a reference, an
answer, a grade, a call (every attempt, failures included), an analysis. The
latest row of a kind wins (`latest_*` views), so regenerating an answer or a
grade is an insert, and a grade of a superseded answer simply stops counting.
Only the run state, the providers and the model footprints are updated in place.

Which steps of a run are finished is not stored: a step is finished when its
result row exists (`finished_steps`). A crash between two steps therefore needs
no repair.

`snapshot()` assembles everything the UI and the exports show in one dict.
Run state (the list of finished steps) is deliberately not in it.

Pure module apart from the database: no model calls.
"""

import json
import os
import sqlite3
import tempfile
import threading
import time
import uuid
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Self

from .checkpoint import RUN_COMPLETED, RUN_ERROR, RUN_RUNNING, RUN_STOPPED
from .edits import GRADE_MODES, REGRADE_ALL
from .events import PERSISTENT_EVENT_TYPES
from .kinds import PROVIDER_KINDS
from .project import (
    Project,
    ProjectError,
    definition_sha256,
    grading_profile_sha256,
    layer_hashes,
    parse_project,
    resolved_params,
    to_text,
)
from .run import (
    PHASE_ANSWER,
    PHASE_GRADING,
    PHASE_REFERENCE,
    PHASE_SUMMARY,
    step_key,
)
from .scoring import (
    STATUS_GENERATION_ERROR,
    STATUS_JUDGE_ERROR,
    recommend,
    summarize_questions,
)

FORMAT_VERSION = 8
_PAGE_SIZE = 500
DB_SUFFIX = ".sqlite"

KIND_REFERENCE = "reference"
KIND_ANSWER = "answer"
KIND_GRADE = "grade"
KIND_SUMMARY = "summary"

# What `Store.reset` can make be done again.
RESET_KINDS = ("reference", "answer", "grade")

OUTCOME_OK = "ok"
OUTCOME_ERROR = "error"

MODES = ("local", "cloud")
_RUN_STATES = (RUN_RUNNING, RUN_COMPLETED, RUN_STOPPED, RUN_ERROR)
_MODEL_FIELDS = (
    "digest",
    "quantization",
    "size_bytes",
    "memory_bytes",
    "vram_bytes",
    "n_ctx",
)


class StoreError(Exception):
    """Raised when a run file cannot be created or opened."""


def run_path(history_dir: str, run_id: str) -> str:
    """The file of a run: `<history_dir>/<run_id>.sqlite`."""
    return os.path.join(history_dir, f"{run_id}{DB_SUFFIX}")


_SCHEMA = """
CREATE TABLE run (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    run_id TEXT NOT NULL,
    title TEXT,
    definition TEXT NOT NULL,
    schema_version INTEGER NOT NULL,
    lmao_version TEXT,
    definition_sha256 TEXT NOT NULL,
    answers_sha256 TEXT NOT NULL,
    grading_sha256 TEXT NOT NULL,
    scoring_sha256 TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('local', 'cloud')),
    status TEXT NOT NULL,
    error TEXT,
    error_kind TEXT CHECK (error_kind IN ('unload_failed')),
    warnings TEXT NOT NULL DEFAULT '[]',
    total_steps INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    finished_at TEXT
);

CREATE TABLE providers (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    exposure TEXT CHECK (exposure IN ('loopback', 'host', 'network')),
    can_unload INTEGER NOT NULL,
    runtime_name TEXT,
    runtime_version TEXT
);

CREATE TABLE models (
    provider_id TEXT NOT NULL,
    model TEXT NOT NULL,
    digest TEXT,
    quantization TEXT,
    size_bytes INTEGER,
    memory_bytes INTEGER,
    vram_bytes INTEGER,
    n_ctx INTEGER,
    PRIMARY KEY (provider_id, model)
);

CREATE TABLE hosts (
    id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    hardware_class TEXT,
    at TEXT NOT NULL
);

CREATE TABLE calls (
    seq INTEGER PRIMARY KEY,
    id TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL CHECK (kind IN ('reference', 'answer', 'grade', 'summary')),
    provider_id TEXT NOT NULL,
    model TEXT NOT NULL,
    runtime_version TEXT,
    attempt INTEGER NOT NULL,
    outcome TEXT NOT NULL CHECK (outcome IN ('ok', 'error')),
    error TEXT,
    at TEXT NOT NULL,
    load_sec REAL,
    eval_sec REAL,
    total_sec REAL,
    prompt_tokens INTEGER,
    output_tokens INTEGER,
    tokens_per_second REAL,
    concurrency INTEGER,
    host_id TEXT REFERENCES hosts (id),
    params TEXT NOT NULL
);

CREATE TABLE reference_answers (
    seq INTEGER PRIMARY KEY,
    id TEXT NOT NULL UNIQUE,
    question_id TEXT NOT NULL,
    text TEXT,
    source TEXT NOT NULL CHECK (source IN ('generated', 'provided', 'none')),
    call_id TEXT REFERENCES calls (id),
    at TEXT NOT NULL
);
CREATE INDEX reference_answers_question ON reference_answers (question_id, seq);

CREATE TABLE answers (
    seq INTEGER PRIMARY KEY,
    id TEXT NOT NULL UNIQUE,
    question_id TEXT NOT NULL,
    candidate_id TEXT NOT NULL,
    input_sha256 TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('ok', 'truncated', 'generation_error')),
    text TEXT NOT NULL,
    done_reason TEXT,
    error TEXT,
    truncated INTEGER NOT NULL,
    call_id TEXT REFERENCES calls (id),
    at TEXT NOT NULL
);
CREATE INDEX answers_slot ON answers (candidate_id, question_id, seq);

CREATE TABLE grading_profiles (
    id TEXT PRIMARY KEY,
    provider_id TEXT NOT NULL,
    model TEXT NOT NULL,
    params TEXT NOT NULL,
    at TEXT NOT NULL
);

CREATE TABLE grades (
    seq INTEGER PRIMARY KEY,
    id TEXT NOT NULL UNIQUE,
    answer_id TEXT NOT NULL REFERENCES answers (id),
    reference_id TEXT REFERENCES reference_answers (id),
    profile_id TEXT NOT NULL REFERENCES grading_profiles (id),
    status TEXT NOT NULL CHECK (status IN ('ok', 'judge_error')),
    category TEXT,
    score INTEGER,
    comment TEXT NOT NULL,
    error TEXT,
    call_id TEXT REFERENCES calls (id),
    at TEXT NOT NULL
);
CREATE INDEX grades_answer ON grades (answer_id, seq);

CREATE TABLE resets (
    seq INTEGER PRIMARY KEY,
    id TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL CHECK (kind IN ('reference', 'answer', 'grade', 'analysis')),
    question_id TEXT,
    candidate_id TEXT,
    reason TEXT,
    at TEXT NOT NULL
);
CREATE INDEX resets_slot ON resets (kind, question_id, candidate_id);

CREATE TABLE analyses (
    seq INTEGER PRIMARY KEY,
    id TEXT NOT NULL UNIQUE,
    profile_id TEXT NOT NULL REFERENCES grading_profiles (id),
    scoring TEXT NOT NULL,
    summary TEXT NOT NULL,
    call_id TEXT REFERENCES calls (id),
    at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    type TEXT NOT NULL,
    payload TEXT NOT NULL
);

-- A reset is newer than a row when its id is greater (ids are time-ordered).
CREATE VIEW latest_references AS
    SELECT r.* FROM reference_answers r
    WHERE r.seq = (
        SELECT MAX(s.seq) FROM reference_answers s WHERE s.question_id = r.question_id
    )
    AND NOT EXISTS (
        SELECT 1 FROM resets x
        WHERE x.kind = 'reference' AND x.question_id = r.question_id AND x.id > r.id
    );

CREATE VIEW latest_answers AS
    SELECT a.* FROM answers a
    WHERE a.seq = (
        SELECT MAX(b.seq) FROM answers b
        WHERE b.candidate_id = a.candidate_id AND b.question_id = a.question_id
    )
    AND NOT EXISTS (
        SELECT 1 FROM resets x
        WHERE x.kind = 'answer' AND x.candidate_id = a.candidate_id
          AND x.question_id = a.question_id AND x.id > a.id
    );

CREATE VIEW latest_grades AS
    SELECT g.* FROM grades g
    WHERE g.seq = (SELECT MAX(h.seq) FROM grades h WHERE h.answer_id = g.answer_id)
    AND NOT EXISTS (
        SELECT 1 FROM resets x JOIN answers a ON a.id = g.answer_id
        WHERE x.kind = 'grade' AND x.candidate_id = a.candidate_id
          AND x.question_id = a.question_id AND x.id > g.id
    );
"""

# An answer is graded when it has a grade row, or when there is nothing to grade.
_GRADED = (
    "(a.status = 'generation_error' "
    "OR EXISTS (SELECT 1 FROM latest_grades g WHERE g.answer_id = a.id))"
)

# The candidates of the definition: a removed candidate keeps its rows, which no
# longer count. One bound parameter, a JSON list of ids (`Store._active`).
_ACTIVE = "a.candidate_id IN (SELECT value FROM json_each(?))"

# The last analysis, unless a result or a reset is newer than it.
_CURRENT_ANALYSIS = """
SELECT an.id, an.summary FROM analyses an
WHERE an.seq = (SELECT MAX(seq) FROM analyses)
  AND NOT EXISTS (SELECT 1 FROM answers x WHERE x.id > an.id)
  AND NOT EXISTS (SELECT 1 FROM grades x WHERE x.id > an.id)
  AND NOT EXISTS (SELECT 1 FROM reference_answers x WHERE x.id > an.id)
  AND NOT EXISTS (SELECT 1 FROM resets x WHERE x.id > an.id)
"""

_ANSWERS_SQL = """
SELECT a.id, a.question_id, a.candidate_id, a.status, a.text, a.done_reason,
       a.error, a.truncated, c.load_sec, c.eval_sec, c.total_sec,
       c.output_tokens, c.tokens_per_second
FROM latest_answers a LEFT JOIN calls c ON c.id = a.call_id
"""

_GRADES_SQL = """
SELECT g.answer_id, g.status, g.category, g.score, g.comment, g.error,
       p.provider_id AS judge_provider, p.model AS judge_model
FROM latest_grades g JOIN grading_profiles p ON p.id = g.profile_id
"""


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


_uuid7_lock = threading.Lock()
_uuid7_last_ms = -1
_uuid7_last_seq = 0


def _new_id() -> str:
    """A time-ordered id that stays unique when runs from several machines merge."""
    if hasattr(uuid, "uuid7"):
        return str(uuid.uuid7())
    # Strictly monotonic RFC 9562 UUIDv7 fallback for Python 3.12-3.13:
    # latest_* SQL views compare `x.id > r.id` across rows created in the same ms.
    global _uuid7_last_ms, _uuid7_last_seq
    with _uuid7_lock:
        timestamp_ms = time.time_ns() // 1_000_000
        if timestamp_ms <= _uuid7_last_ms:
            timestamp_ms = _uuid7_last_ms
            seq = _uuid7_last_seq + 1
            if seq > 0x0FFF:
                timestamp_ms += 1
                seq = 0
        else:
            seq = int.from_bytes(os.urandom(2), "big") & 0x07FF
        _uuid7_last_ms = timestamp_ms
        _uuid7_last_seq = seq
    rand = os.urandom(8)
    raw = bytearray(16)
    raw[0:6] = timestamp_ms.to_bytes(6, "big")
    raw[6] = 0x70 | (seq >> 8)
    raw[7] = seq & 0xFF
    raw[8] = (rand[0] & 0x3F) | 0x80
    raw[9:16] = rand[1:8]
    return str(uuid.UUID(bytes=bytes(raw)))


def total_steps(project: Project) -> int:
    """Q * (1 + 2M) + 1: references, answers, grades and the summary."""
    return len(project.questions) * (1 + 2 * len(project.candidates)) + 1


_SUMMED_METRICS = (
    "total_time_sec",
    "load_time_sec",
    "eval_time_sec",
    "tokens_generated",
)


def empty_metrics() -> dict:
    return {
        "total_time_sec": 0,
        "load_time_sec": 0,
        "eval_time_sec": 0,
        "tokens_generated": 0,
        "tokens_per_second": 0,
    }


def add_metrics(total: dict, metrics: dict) -> None:
    for key in _SUMMED_METRICS:
        total[key] = round(total[key] + metrics[key], 2)
    if total["eval_time_sec"] > 0:
        total["tokens_per_second"] = round(
            total["tokens_generated"] / total["eval_time_sec"], 2
        )


def _connect(path: str, *, readonly: bool, durable: bool) -> sqlite3.Connection:
    connection = sqlite3.connect(path, check_same_thread=False)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 5000")
    # FULL: a committed step survives a power loss. NORMAL survives a crash of
    # the process, which is enough for tests.
    connection.execute(f"PRAGMA synchronous = {'FULL' if durable else 'NORMAL'}")
    if readonly:
        connection.execute("PRAGMA query_only = ON")
    return connection


# --- calls ------------------------------------------------------------------


@dataclass(frozen=True)
class CallRecord:
    """One attempt to call a model, whatever came of it.

    Attributes:
        provider_id (str): The provider of the project that served the call.
        model (str): The model name as the provider knows it.
        outcome (str): "ok" or "error".
        attempt (int): 1 for the first try, more for retries.
        runtime_version (str | None): The server version when the call was made.
        params (dict): The parameters that were sent, as resolved.
    """

    provider_id: str
    model: str
    outcome: str = OUTCOME_OK
    error: str | None = None
    attempt: int = 1
    runtime_version: str | None = None
    load_sec: float | None = None
    eval_sec: float | None = None
    total_sec: float | None = None
    prompt_tokens: int | None = None
    output_tokens: int | None = None
    tokens_per_second: float | None = None
    concurrency: int | None = None
    params: dict = field(default_factory=dict)

    @classmethod
    def from_result(
        cls,
        provider_id: str,
        model: str,
        result: dict,
        *,
        attempt: int = 1,
        params: dict | None = None,
        runtime_version: str | None = None,
        concurrency: int | None = None,
    ) -> Self:
        """Builds the record from the result of `Provider.generate`."""
        common = {
            "attempt": attempt,
            "params": params or {},
            "runtime_version": runtime_version,
            "concurrency": concurrency,
        }
        if not result["success"]:
            return cls(
                provider_id,
                model,
                outcome=OUTCOME_ERROR,
                error=result.get("error"),
                **common,
            )
        metrics = result["metrics"]
        return cls(
            provider_id,
            model,
            load_sec=metrics["load_time_sec"],
            eval_sec=metrics["eval_time_sec"],
            total_sec=metrics["total_time_sec"],
            prompt_tokens=result["prompt_eval_count"],
            output_tokens=metrics["tokens_generated"],
            tokens_per_second=metrics["tokens_per_second"],
            **common,
        )


# --- the store --------------------------------------------------------------


class Store:
    """The database of one run.

    Attributes:
        path (str): The file of the run.
        project (Project): The definition of the run, read from the database.
        profile_id (str): The id of the grading profile of this run.
    """

    def __init__(self, path: str, project: Project, connection: sqlite3.Connection):
        self.path = path
        self._conn = connection
        self._lock = threading.RLock()
        self._use(project)

    def _use(self, project: Project) -> None:
        """Takes a project as the definition of the run: everything derived
        from it."""
        self.project = project
        self.profile_id = grading_profile_sha256(project)
        self._questions = {q.id: q for q in project.questions}
        self._question_ids = set(self._questions)
        self._candidate_ids = {c.id for c in project.candidates}
        self._active = json.dumps(sorted(self._candidate_ids))

    # --- create, open, close ------------------------------------------------

    @classmethod
    def create(
        cls,
        path: str,
        project: Project,
        *,
        run_id: str,
        mode: str,
        text: str | None = None,
        lmao_version: str | None = None,
        exposures: Mapping[str, str] | None = None,
        durable: bool = True,
    ) -> Self:
        """Starts a run: one database that holds the project and no results yet.

        Args:
            path (str): The file of the run (see `run_path`). Its directory is
                created if missing.
            project (Project): The definition of the run.
            run_id (str): The id of this execution.
            mode (str): "local" or "cloud".
            text (str, optional): The project file as it was given, kept byte for
                byte inside the database. Defaults to the canonical text of
                `project`.
            lmao_version (str, optional): The version that makes the run.
            exposures (Mapping, optional): Where each provider is reachable
                (`loopback`, `host` or `network`), by provider id.
            durable (bool, optional): False skips the fsync of every step.

        Raises:
            StoreError: If the file already exists or `text` is not the project.
        """
        if mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}.")
        text = to_text(project) if text is None else text
        try:
            written = parse_project(text)
        except ProjectError as e:
            raise StoreError(f"the project text is not valid: {e}") from None
        if definition_sha256(written) != definition_sha256(project):
            raise StoreError("the project text is not the project.")

        if os.path.exists(path):
            raise StoreError("this file already holds a run.")
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)

        connection = _connect(path, readonly=False, durable=durable)
        try:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(_SCHEMA)
            connection.execute(f"PRAGMA user_version = {FORMAT_VERSION}")
            layers = layer_hashes(project)
            profile = project.judge
            with connection:
                connection.execute(
                    "INSERT INTO run (id, run_id, title, definition, "
                    "schema_version, lmao_version, definition_sha256, "
                    "answers_sha256, grading_sha256, scoring_sha256, mode, status, "
                    "total_steps, created_at) "
                    "VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        run_id,
                        project.title or None,
                        text,
                        FORMAT_VERSION,
                        lmao_version,
                        definition_sha256(project),
                        layers["answers"],
                        layers["grading"],
                        layers["scoring"],
                        mode,
                        RUN_RUNNING,
                        total_steps(project),
                        _now(),
                    ),
                )
                where = exposures or {}
                connection.executemany(
                    "INSERT INTO providers (id, kind, exposure, can_unload) "
                    "VALUES (?, ?, ?, ?)",
                    [
                        (
                            p.id,
                            p.kind,
                            where.get(p.id),
                            int(PROVIDER_KINDS[p.kind].can_unload),
                        )
                        for p in project.providers
                    ],
                )
                connection.execute(
                    "INSERT INTO grading_profiles (id, provider_id, model, params, at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (
                        grading_profile_sha256(project),
                        profile.provider,
                        profile.model,
                        json.dumps(resolved_params(project, profile), sort_keys=True),
                        _now(),
                    ),
                )
        except BaseException:
            connection.close()
            for suffix in ("", "-wal", "-shm"):
                if os.path.exists(path + suffix):
                    os.remove(path + suffix)
            raise
        return cls(path, project, connection)

    @classmethod
    def open(cls, path: str, *, readonly: bool = False, durable: bool = True) -> Self:
        """Opens the run of a file.

        Args:
            readonly (bool, optional): A connection that cannot write, for readers
                that run beside the process that owns the run.

        Raises:
            StoreError: If the file is not a run of this format.
        """
        if not os.path.isfile(path):
            raise StoreError("this file does not hold a run.")

        connection = None
        try:
            connection = _connect(path, readonly=readonly, durable=durable)
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version != FORMAT_VERSION:
                raise StoreError(
                    f"unsupported run format {version}: expected {FORMAT_VERSION}."
                )
            row = connection.execute("SELECT definition FROM run").fetchone()
        except sqlite3.DatabaseError as e:
            if connection is not None:
                connection.close()
            raise StoreError(f"cannot read {os.path.basename(path)}: {e}") from None
        except StoreError:
            connection.close()
            raise

        if row is None:
            connection.close()
            raise StoreError("this file does not hold a run.")
        try:
            project = parse_project(row[0])
        except ProjectError as e:
            connection.close()
            raise StoreError(f"cannot read the project of this run: {e}") from None
        if not readonly:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS events ("
                "seq INTEGER PRIMARY KEY AUTOINCREMENT, "
                "ts TEXT NOT NULL, type TEXT NOT NULL, payload TEXT NOT NULL)"
            )
            connection.commit()
        return cls(path, project, connection)

    def append_event(self, event: dict) -> int | None:
        """Persists a v1 event when its type is persistent; returns its `seq`."""
        event_type = event.get("type")
        if event_type not in PERSISTENT_EVENT_TYPES:
            return None
        with self._lock:
            cursor = self._conn.execute(
                "INSERT INTO events (ts, type, payload) VALUES (?, ?, ?)",
                (event["ts"], event_type, json.dumps(event, ensure_ascii=False)),
            )
            self._conn.commit()
            return int(cursor.lastrowid)

    def events(self, *, after_seq: int = 0) -> list[dict]:
        """Returns persisted v1 events ordered by `seq` strictly above `after_seq`."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT seq, payload FROM events WHERE seq > ? ORDER BY seq",
                (after_seq,),
            ).fetchall()
        out: list[dict] = []
        for seq, payload in rows:
            item = json.loads(payload)
            item["seq"] = seq
            out.append(item)
        return out

    def mark_stopped_if_running(self) -> bool:
        """Marks a crashed `running` run as `stopped`; returns True if changed."""
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE run SET status = 'stopped' WHERE status = 'running'"
            )
            self._conn.commit()
            return cursor.rowcount > 0

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # --- run state ----------------------------------------------------------

    def status(self) -> dict:
        """The run row: identity, hashes, state and the planned number of steps."""
        with self._lock:
            return dict(self._conn.execute("SELECT * FROM run").fetchone())

    def set_status(
        self,
        status: str,
        *,
        error: str | None = None,
        error_kind: str | None = None,
        finished_at: str | None = None,
    ) -> None:
        """Sets the state of the run. A running run has no end time and no error."""
        if status not in _RUN_STATES:
            raise ValueError(f"status must be one of {_RUN_STATES}.")
        if status == RUN_RUNNING:
            error, error_kind, finished_at = None, None, None
        else:
            finished_at = finished_at or _now()
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE run SET status = ?, error = ?, error_kind = ?, "
                "finished_at = ? WHERE id = 1",
                (status, error, error_kind, finished_at),
            )

    def set_title(self, title: str | None) -> None:
        """Names the run. An empty title restores the default name."""
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE run SET title = ? WHERE id = 1", (title or None,)
            )

    def set_warnings(self, warnings: list[str]) -> None:
        """Records what is wrong with the way the servers were set up. Every
        execution reports it afresh, so the list is replaced."""
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE run SET warnings = ? WHERE id = 1", (json.dumps(warnings),)
            )

    def set_runtime(self, provider_id: str, name: str | None, version: str | None):
        """Records the engine and server version behind a provider."""
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE providers SET runtime_name = ?, runtime_version = ? "
                "WHERE id = ?",
                (name, version, provider_id),
            )

    def upsert_model(self, provider_id: str, model: str, **fields) -> None:
        """Records what is known about a model: digest, quantization, size on
        disk, memory and VRAM while loaded. A field that is not given (or None)
        keeps its value."""
        unknown = sorted(set(fields) - set(_MODEL_FIELDS))
        if unknown:
            raise ValueError(f"unknown model field '{unknown[0]}'.")
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO models (provider_id, model) VALUES (?, ?)",
                (provider_id, model),
            )
            for name, value in fields.items():
                if value is not None:
                    # `name` is checked against _MODEL_FIELDS above.
                    self._conn.execute(
                        f"UPDATE models SET {name} = ? "
                        "WHERE provider_id = ? AND model = ?",
                        (value, provider_id, model),
                    )

    # --- results ------------------------------------------------------------

    def _insert(self, table: str, **values) -> str:
        """Adds an immutable row. Table and column names come from this module."""
        row_id = _new_id()
        columns = ["id", "at", *values]
        marks = ", ".join("?" for _ in columns)
        self._conn.execute(
            f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({marks})",
            [row_id, _now(), *values.values()],
        )
        return row_id

    def add_call(self, kind: str, call: CallRecord) -> str:
        """Records one attempt. Returns its id."""
        with self._lock, self._conn:
            return self._insert(
                "calls",
                kind=kind,
                provider_id=call.provider_id,
                model=call.model,
                runtime_version=call.runtime_version,
                attempt=call.attempt,
                outcome=call.outcome,
                error=call.error,
                load_sec=call.load_sec,
                eval_sec=call.eval_sec,
                total_sec=call.total_sec,
                prompt_tokens=call.prompt_tokens,
                output_tokens=call.output_tokens,
                tokens_per_second=call.tokens_per_second,
                concurrency=call.concurrency,
                params=json.dumps(call.params, sort_keys=True),
            )

    def add_reference(
        self,
        question_id: str,
        text: str | None,
        source: str,
        call_id: str | None = None,
    ) -> str:
        """Records the reference of a question: generated, provided, or none (the
        judge could not write one). It finishes the reference step."""
        self._known_question(question_id)
        with self._lock, self._conn:
            return self._insert(
                "reference_answers",
                question_id=question_id,
                text=text,
                source=source,
                call_id=call_id,
            )

    def add_answer(
        self,
        question_id: str,
        candidate_id: str,
        *,
        status: str,
        text: str,
        done_reason: str | None,
        error: str | None,
        truncated: bool,
        call_id: str | None,
        input_sha256: str,
    ) -> str:
        """Records an answer. It finishes the answer step of its slot, and a new
        answer for the same slot replaces the old one (and its grades)."""
        self._known_question(question_id)
        if candidate_id not in self._candidate_ids:
            raise StoreError(f"unknown candidate '{candidate_id}'.")
        with self._lock, self._conn:
            return self._insert(
                "answers",
                question_id=question_id,
                candidate_id=candidate_id,
                input_sha256=input_sha256,
                status=status,
                text=text,
                done_reason=done_reason,
                error=error,
                truncated=int(truncated),
                call_id=call_id,
            )

    def add_grade(
        self,
        answer_id: str,
        *,
        status: str,
        category: str | None,
        score: int | None,
        comment: str,
        error: str | None,
        call_id: str | None,
    ) -> str:
        """Records the judge's grade of an answer, or the failure to get one. It
        finishes the grading step. The reference it was graded against is the
        latest one of the question."""
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT r.id FROM answers a "
                "LEFT JOIN latest_references r ON r.question_id = a.question_id "
                "WHERE a.id = ?",
                (answer_id,),
            ).fetchone()
            if row is None:
                raise StoreError(f"unknown answer '{answer_id}'.")
            return self._insert(
                "grades",
                answer_id=answer_id,
                reference_id=row[0],
                profile_id=self.profile_id,
                status=status,
                category=category,
                score=score,
                comment=comment,
                error=error,
                call_id=call_id,
            )

    def add_analysis(self, summary: dict, call_id: str | None = None) -> str:
        """Records the final summary: aggregates, recommendation and the judge's
        text. It finishes the summary step."""
        with self._lock, self._conn:
            return self._insert(
                "analyses",
                profile_id=self.profile_id,
                scoring=json.dumps(self.project.scoring.as_dict()),
                summary=json.dumps(summary),
                call_id=call_id,
            )

    def _known_question(self, question_id: str) -> None:
        if question_id not in self._question_ids:
            raise StoreError(f"unknown question '{question_id}'.")

    # --- what is finished ---------------------------------------------------

    def finished_steps(self) -> set[str]:
        """The keys of the finished steps, as the run counts them
        (`phase:model:question`), derived from the result rows."""
        judge = self.project.judge.model
        labels = {c.id: c.label for c in self.project.candidates}
        steps = set()
        with self._lock:
            for (question,) in self._conn.execute(
                "SELECT question_id FROM latest_references"
            ):
                steps.add(step_key(PHASE_REFERENCE, judge, question))
            for candidate, question in self._conn.execute(
                "SELECT candidate_id, question_id FROM latest_answers"
            ):
                if candidate in labels:
                    steps.add(step_key(PHASE_ANSWER, labels[candidate], question))
            for candidate, question in self._conn.execute(
                f"SELECT a.candidate_id, a.question_id FROM latest_answers a "
                f"WHERE {_GRADED}"
            ):
                if candidate in labels:
                    steps.add(step_key(PHASE_GRADING, labels[candidate], question))
            if self._current_analysis() is not None:
                steps.add(step_key(PHASE_SUMMARY, judge))
        return steps

    def done_count(self) -> int:
        """How many steps are finished: `len(finished_steps())` without building
        the keys, for listings."""
        with self._lock:
            one = self._conn.execute
            active = (self._active,)
            return (
                one("SELECT COUNT(*) FROM latest_references").fetchone()[0]
                + one(
                    f"SELECT COUNT(*) FROM latest_answers a WHERE {_ACTIVE}", active
                ).fetchone()[0]
                + one(
                    f"SELECT COUNT(*) FROM latest_answers a "
                    f"WHERE {_GRADED} AND {_ACTIVE}",
                    active,
                ).fetchone()[0]
                + (1 if self._current_analysis() is not None else 0)
            )

    def pending_references(self) -> Iterator:
        """Questions that do not yet have a reference row in the store."""
        done: set[str] = set()
        last_seq = 0
        while True:
            with self._lock:
                rows = self._conn.execute(
                    "SELECT seq, question_id FROM latest_references "
                    "WHERE seq > ? ORDER BY seq LIMIT ?",
                    (last_seq, _PAGE_SIZE),
                ).fetchall()
            if not rows:
                break
            last_seq = rows[-1][0]
            done.update(row[1] for row in rows)
        for question in self.project.questions:
            if question.id not in done:
                yield question

    def pending_answers(self, candidate_id: str) -> Iterator:
        """Questions a candidate has not yet answered."""
        done: set[str] = set()
        last_seq = 0
        while True:
            with self._lock:
                rows = self._conn.execute(
                    "SELECT seq, question_id FROM latest_answers "
                    "WHERE candidate_id = ? AND seq > ? ORDER BY seq LIMIT ?",
                    (candidate_id, last_seq, _PAGE_SIZE),
                ).fetchall()
            if not rows:
                break
            last_seq = rows[-1][0]
            done.update(row[1] for row in rows)
        for question in self.project.questions:
            if question.id not in done:
                yield question

    def pending_grades(self) -> Iterator[dict]:
        """Latest answers of the candidates of the run that still need grading
        (excludes generation errors)."""
        last_seq = 0
        while True:
            with self._lock:
                rows = self._conn.execute(
                    f"SELECT a.seq, a.id, a.candidate_id, a.question_id "
                    f"FROM latest_answers a "
                    f"WHERE NOT ({_GRADED}) AND {_ACTIVE} AND a.seq > ? "
                    f"ORDER BY a.seq LIMIT ?",
                    (self._active, last_seq, _PAGE_SIZE),
                ).fetchall()
            if not rows:
                break
            last_seq = rows[-1][0]
            for row in rows:
                yield {
                    "answer_id": row[1],
                    "candidate_id": row[2],
                    "question_id": row[3],
                }

    def grading_input(self, answer_id: str) -> dict:
        """Returns the minimal input needed to grade one answer."""
        with self._lock:
            row = self._conn.execute(
                "SELECT a.id, a.question_id, a.candidate_id, a.status, "
                "a.text, a.truncated, r.text AS reference_text "
                "FROM answers a "
                "LEFT JOIN latest_references r ON r.question_id = a.question_id "
                "WHERE a.id = ?",
                (answer_id,),
            ).fetchone()
        if row is None:
            raise StoreError(f"unknown answer '{answer_id}'.")
        question = self._questions[row["question_id"]]
        return {
            "answer_id": row["id"],
            "question_id": row["question_id"],
            "candidate_id": row["candidate_id"],
            "status": row["status"],
            "question": question.question,
            "specific_rationale": question.specific_rationale,
            "reference": row["reference_text"],
            "answer": row["text"],
            "truncated": bool(row["truncated"]),
        }

    def scoring_rows(self) -> Iterator[tuple[str, list[dict]]]:
        """Yields `(label, rows)` one candidate at a time, bounded by model."""
        for candidate in self.project.candidates:
            rows_for_model: list[dict] = []
            last_seq = 0
            while True:
                with self._lock:
                    rows = self._conn.execute(
                        "SELECT a.seq, a.question_id, a.status, "
                        "LENGTH(a.text) AS chars, "
                        "c.total_sec, c.load_sec, c.eval_sec, "
                        "c.output_tokens, c.tokens_per_second, "
                        "g.status AS grade_status, g.score, "
                        "r.id IS NOT NULL AS has_ref, "
                        "r.text IS NULL AS ref_is_none "
                        "FROM latest_answers a "
                        "LEFT JOIN calls c ON c.id = a.call_id "
                        "LEFT JOIN latest_grades g ON g.answer_id = a.id "
                        "LEFT JOIN latest_references r "
                        "ON r.question_id = a.question_id "
                        "WHERE a.candidate_id = ? AND a.seq > ? "
                        "ORDER BY a.seq LIMIT ?",
                        (candidate.id, last_seq, _PAGE_SIZE),
                    ).fetchall()
                if not rows:
                    break
                last_seq = rows[-1][0]
                for row in rows:
                    grade_status = row["grade_status"]
                    status = (
                        STATUS_JUDGE_ERROR
                        if grade_status == STATUS_JUDGE_ERROR
                        else row["status"]
                    )
                    if row["status"] != STATUS_GENERATION_ERROR:
                        total = row["total_sec"]
                        load = row["load_sec"]
                        evaluation = row["eval_sec"]
                        chars = row["chars"]
                        tps = row["tokens_per_second"]
                        tokens = row["output_tokens"]
                        cps = round(chars / evaluation, 2) if evaluation else None
                        time_sec = (
                            round(max(total - load, 0), 2)
                            if total is not None and load is not None
                            else None
                        )
                    else:
                        tps = cps = time_sec = tokens = chars = None
                    no_ref = (
                        bool(row["ref_is_none"])
                        if row["has_ref"]
                        else self._questions[row["question_id"]].reference is None
                    )
                    rows_for_model.append(
                        {
                            "status": status,
                            "score": (
                                row["score"]
                                if grade_status != STATUS_JUDGE_ERROR
                                else None
                            ),
                            "no_reference": no_ref,
                            "tps": tps,
                            "cps": cps,
                            "time_sec": time_sec,
                            "tokens": tokens,
                            "chars": chars,
                        }
                    )
            yield candidate.label, rows_for_model

    def reference_statuses(self) -> dict[str, tuple[str, bool]]:
        """Question id to (source, has_text) for latest references."""
        refs: dict[str, tuple[str, bool]] = {}
        last_seq = 0
        while True:
            with self._lock:
                rows = self._conn.execute(
                    "SELECT seq, question_id, source, text IS NOT NULL "
                    "FROM latest_references WHERE seq > ? ORDER BY seq LIMIT ?",
                    (last_seq, _PAGE_SIZE),
                ).fetchall()
            if not rows:
                break
            last_seq = rows[-1][0]
            for _, qid, source, has_text in rows:
                refs[qid] = (source, bool(has_text))
        return refs

    def answer_and_grade_statuses(
        self,
    ) -> tuple[
        dict[tuple[str, str], tuple[str, str | None]],
        dict[tuple[str, str], tuple[str, str | None]],
    ]:
        """Light status maps (candidate_id, question_id) -> (status, error)."""
        answers: dict[tuple[str, str], tuple[str, str | None]] = {}
        grades: dict[tuple[str, str], tuple[str, str | None]] = {}
        last_seq = 0
        while True:
            with self._lock:
                rows = self._conn.execute(
                    "SELECT a.seq, a.candidate_id, a.question_id, a.status, a.error, "
                    "g.status AS grade_status, g.error AS grade_error "
                    "FROM latest_answers a "
                    "LEFT JOIN latest_grades g ON g.answer_id = a.id "
                    "WHERE a.seq > ? ORDER BY a.seq LIMIT ?",
                    (last_seq, _PAGE_SIZE),
                ).fetchall()
            if not rows:
                break
            last_seq = rows[-1][0]
            for _, cid, qid, status, error, g_status, g_error in rows:
                answers[(cid, qid)] = (status, error)
                if g_status is not None:
                    grades[(cid, qid)] = (g_status, g_error)
        return answers, grades

    def has_analysis(self) -> bool:
        """The summary exists and still describes the results."""
        return self._current_analysis() is not None

    def footprints(self) -> dict[str, dict]:
        """What is known about the size of every candidate, by label: size on
        disk, memory and VRAM while loaded. None where it is not known."""
        with self._lock:
            rows = {
                (row["provider_id"], row["model"]): row
                for row in self._conn.execute("SELECT * FROM models")
            }
        footprints = {}
        for candidate in self.project.candidates:
            row = rows.get((candidate.provider, candidate.model))
            footprints[candidate.label] = {
                name: row[name] if row is not None else None
                for name in ("size_bytes", "memory_bytes", "vram_bytes")
            }
        return footprints

    # --- edits ---------------------------------------------------------------
    # An edit deletes nothing: it changes the definition and appends resets, and
    # the latest_* views, `pending_*` and `_current_analysis` follow. A resumed
    # run therefore redoes exactly what the edit made stale. After an edit a
    # finished run is `stopped`, so that it can be resumed.

    def _current_analysis(self):
        """The last analysis, if it still describes the results: no answer,
        grade, reference or reset is newer (ids are time-ordered)."""
        with self._lock:
            return self._conn.execute(_CURRENT_ANALYSIS).fetchone()

    def used_candidate_ids(self) -> set[str]:
        """Every candidate id the run has had. A removed candidate keeps its
        rows, so its id is never given to another candidate."""
        with self._lock:
            rows = self._conn.execute("SELECT DISTINCT candidate_id FROM answers")
            return {row[0] for row in rows} | self._candidate_ids

    def removed_candidates(self) -> list[dict]:
        """Candidates that answered in this run but were later removed from its
        definition, using their latest recorded call for provider and model."""
        with self._lock:
            active = set(self._candidate_ids)
            rows = self._conn.execute(
                """
                SELECT a.candidate_id, c.provider_id, c.model
                FROM answers a
                JOIN calls c ON c.id = a.call_id
                ORDER BY a.seq DESC
                """
            ).fetchall()
        seen: set[str] = set()
        removed = []
        for candidate_id, provider, model in rows:
            if candidate_id in active or candidate_id in seen:
                continue
            seen.add(candidate_id)
            removed.append(
                {
                    "id": candidate_id,
                    "label": model,
                    "provider": provider,
                    "model": model,
                }
            )
        return sorted(removed, key=lambda item: item["id"])

    def _reopen(self) -> None:
        """A finished run, or one that died while running, can be resumed."""
        self._conn.execute(
            "UPDATE run SET status = ?, finished_at = ? "
            "WHERE id = 1 AND status IN (?, ?)",
            (RUN_STOPPED, _now(), RUN_COMPLETED, RUN_RUNNING),
        )

    def _reset_question(self, question_id: str, reason: str | None) -> None:
        """A new reference is due, and the grades made against the old one go."""
        self._insert(
            "resets",
            kind="reference",
            question_id=question_id,
            candidate_id=None,
            reason=reason,
        )
        for candidate in self.project.candidates:
            self._insert(
                "resets",
                kind="grade",
                question_id=question_id,
                candidate_id=candidate.id,
                reason=reason,
            )

    def reset(
        self,
        kind: str,
        question_id: str,
        candidate_id: str | None = None,
        *,
        reason: str | None = None,
    ) -> None:
        """Makes a step to be done again on the next resume.

        `answer`: the answer of the slot and its grade. `grade`: only the grade.
        `reference`: the reference of the question and the grades made against
        it. The summary is made again in every case.

        Raises:
            ValueError: For an unknown kind, or a candidate given for a reference.
            StoreError: For an unknown question or candidate.
        """
        if kind not in RESET_KINDS:
            raise ValueError(f"kind must be one of {RESET_KINDS}.")
        self._known_question(question_id)
        if kind == "reference":
            if candidate_id is not None:
                raise ValueError(
                    "a reference belongs to a question, not to a candidate."
                )
        elif candidate_id not in self._candidate_ids:
            raise StoreError(f"unknown candidate '{candidate_id}'.")
        with self._lock, self._conn:
            if kind == "reference":
                self._reset_question(question_id, reason)
            else:
                self._insert(
                    "resets",
                    kind=kind,
                    question_id=question_id,
                    candidate_id=candidate_id,
                    reason=reason,
                )
            self._reopen()

    def _apply(self, project: Project, mode: str | None, exposures) -> None:
        """Writes a new definition. The caller holds the lock and a transaction."""
        if mode is not None and mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}.")
        layers = layer_hashes(project)
        self._conn.execute(
            "UPDATE run SET definition = ?, definition_sha256 = ?, "
            "answers_sha256 = ?, grading_sha256 = ?, scoring_sha256 = ?, "
            "total_steps = ?, mode = COALESCE(?, mode) WHERE id = 1",
            (
                to_text(project),
                definition_sha256(project),
                layers["answers"],
                layers["grading"],
                layers["scoring"],
                total_steps(project),
                mode,
            ),
        )
        where = exposures or {}
        for provider in project.providers:
            self._conn.execute(
                "INSERT OR IGNORE INTO providers (id, kind, exposure, can_unload) "
                "VALUES (?, ?, ?, ?)",
                (
                    provider.id,
                    provider.kind,
                    where.get(provider.id),
                    int(PROVIDER_KINDS[provider.kind].can_unload),
                ),
            )
            if provider.id in where:
                self._conn.execute(
                    "UPDATE providers SET exposure = ? WHERE id = ?",
                    (where[provider.id], provider.id),
                )
        judge = project.judge
        self._conn.execute(
            "INSERT OR IGNORE INTO grading_profiles "
            "(id, provider_id, model, params, at) VALUES (?, ?, ?, ?, ?)",
            (
                grading_profile_sha256(project),
                judge.provider,
                judge.model,
                json.dumps(resolved_params(project, judge), sort_keys=True),
                _now(),
            ),
        )

    def change_judge(
        self,
        project: Project,
        *,
        grade_mode: str,
        mode: str | None = None,
        exposures: Mapping[str, str] | None = None,
    ) -> None:
        """Puts another judge on the run.

        `regrade_all`: every grade is made again, and so is every reference that
        was not provided. `grade_remaining`: the grades that were made stay;
        only the grades that failed and the references the old judge could not
        write are made again, besides what was never done. The answers are kept
        in both cases.

        Args:
            project (Project): The project with the new judge (see
                `core.edits.with_judge`).
            grade_mode (str): `regrade_all` or `grade_remaining`.
            mode (str, optional): The new `local` or `cloud` mode of the run.
            exposures (Mapping, optional): Where each provider is reachable.
        """
        if grade_mode not in GRADE_MODES:
            raise ValueError(f"grade_mode must be one of {GRADE_MODES}.")
        reason = f"judge changed to {project.judge.model} ({grade_mode})"
        with self._lock, self._conn:
            self._apply(project, mode, exposures)
            if grade_mode == REGRADE_ALL:
                slots = self._conn.execute(
                    f"SELECT a.candidate_id, a.question_id FROM latest_answers a "
                    f"WHERE {_ACTIVE}",
                    (self._active,),
                ).fetchall()
                for question in project.questions:
                    if not question.reference:
                        self._insert(
                            "resets",
                            kind="reference",
                            question_id=question.id,
                            candidate_id=None,
                            reason=reason,
                        )
            else:
                slots = self._conn.execute(
                    "SELECT a.candidate_id, a.question_id FROM latest_answers a "
                    "JOIN latest_grades g ON g.answer_id = a.id "
                    f"WHERE g.status = ? AND {_ACTIVE}",
                    (STATUS_JUDGE_ERROR, self._active),
                ).fetchall()
                unwritten = self._conn.execute(
                    "SELECT question_id FROM latest_references WHERE source = 'none'"
                ).fetchall()
                for (question_id,) in unwritten:
                    self._reset_question(question_id, reason)
            for candidate_id, question_id in slots:
                self._insert(
                    "resets",
                    kind="grade",
                    question_id=question_id,
                    candidate_id=candidate_id,
                    reason=reason,
                )
            self._insert(
                "resets",
                kind="analysis",
                question_id=None,
                candidate_id=None,
                reason=reason,
            )
            self._reopen()
        self._use(project)

    def change_candidates(
        self,
        project: Project,
        *,
        reason: str | None = None,
        mode: str | None = None,
        exposures: Mapping[str, str] | None = None,
    ) -> None:
        """Gives the run another set of candidates (see `core.edits`).

        A candidate that was added is answered and graded on the next resume. One
        that was removed keeps its rows, but they no longer count. The summary
        is made again.
        """
        with self._lock, self._conn:
            self._apply(project, mode, exposures)
            self._insert(
                "resets",
                kind="analysis",
                question_id=None,
                candidate_id=None,
                reason=reason,
            )
            self._reopen()
        self._use(project)

    # --- the file as a whole -------------------------------------------------

    def dump(self) -> bytes:
        """A consistent copy of the run as one file, without a WAL beside it."""
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, f"copy{DB_SUFFIX}")
            copy = sqlite3.connect(path)
            try:
                with self._lock:
                    self._conn.backup(copy)
                copy.execute("PRAGMA journal_mode = DELETE")
            finally:
                copy.close()
            with open(path, "rb") as f:
                return f.read()

    def table_counts(self) -> dict[str, int]:
        """The number of rows of every table of the run file."""
        with self._lock:
            names = self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
            ).fetchall()
            # The names come from the schema of this module's files.
            return {
                name: self._conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
                for (name,) in names
            }

    # --- everything the UI and the exports show -----------------------------

    def snapshot(self) -> dict:
        """The run as one dict: the shape of the results API.

        Entries are flat: the answer, its grade and its timings together, named
        by the label of the candidate. Without a stored analysis (a stopped or
        failed run) the summary is computed from what is graded so far. The list
        of finished steps is not part of it.
        """
        project = self.project
        with self._lock:
            run = dict(self._conn.execute("SELECT * FROM run").fetchone())
            references = {
                row["question_id"]: (row["text"], row["source"])
                for row in self._conn.execute(
                    "SELECT question_id, text, source FROM latest_references"
                )
            }
            answers = self._conn.execute(_ANSWERS_SQL).fetchall()
            grades = {row["answer_id"]: row for row in self._conn.execute(_GRADES_SQL)}
            model_rows = self._conn.execute(
                "SELECT * FROM models ORDER BY provider_id, model"
            ).fetchall()
            providers = self._conn.execute("SELECT * FROM providers").fetchall()
            analysis = self._current_analysis()
            done = self.done_count()
            judges = self._conn.execute(
                "SELECT COUNT(DISTINCT g.profile_id) FROM latest_grades g "
                f"JOIN latest_answers a ON a.id = g.answer_id WHERE {_ACTIVE}",
                (self._active,),
            ).fetchone()[0]

        labels = [c.label for c in project.candidates]
        models = {(row["provider_id"], row["model"]): row for row in model_rows}
        slots = {(a["question_id"], a["candidate_id"]): a for a in answers}

        questions = []
        for question in project.questions:
            provided = (
                question.reference,
                "provided" if question.reference else "none",
            )
            text, source = references.get(question.id, provided)
            results = []
            for candidate in project.candidates:
                answer = slots.get((question.id, candidate.id))
                if answer is not None:
                    results.append(_entry(candidate, answer, grades.get(answer["id"])))
            questions.append(
                {
                    "id": question.id,
                    "tag": question.tag,
                    "question": question.question,
                    "specific_rationale": question.specific_rationale,
                    "reference": {"text": text, "source": source},
                    "no_reference": text is None,
                    "results": results,
                }
            )

        metrics = {label: empty_metrics() for label in labels}
        by_id = {c.id: c.label for c in project.candidates}
        for answer in answers:
            if (
                answer["candidate_id"] in by_id
                and answer["status"] != STATUS_GENERATION_ERROR
                and answer["total_sec"] is not None
            ):
                add_metrics(
                    metrics[by_id[answer["candidate_id"]]],
                    {
                        "total_time_sec": answer["total_sec"],
                        "load_time_sec": answer["load_sec"] or 0,
                        "eval_time_sec": answer["eval_sec"] or 0,
                        "tokens_generated": answer["output_tokens"] or 0,
                    },
                )

        limits = project.scoring.as_dict()
        if analysis is not None:
            summary = json.loads(analysis["summary"])
        else:
            footprints = {}
            for candidate in project.candidates:
                row = models.get((candidate.provider, candidate.model))
                footprints[candidate.label] = {
                    name: row[name] if row is not None else None
                    for name in ("size_bytes", "memory_bytes", "vram_bytes")
                }
            stats = summarize_questions(questions, labels, footprints, limits)
            summary = {
                "models": stats,
                "recommendation": recommend(stats, limits),
                "text": "",
            }

        judge = project.judge
        return {
            "schema_version": FORMAT_VERSION,
            "task_id": run["run_id"],
            "judge_model": judge.model,
            "judge_provider": judge.provider,
            "mode": run["mode"],
            "judge_is_candidate": any(
                c.provider == judge.provider and c.model == judge.model
                for c in project.candidates
            ),
            "mixed_judges": judges > 1,
            "status": run["status"],
            "error": run["error"],
            "error_kind": run["error_kind"],
            "progress": {"done": done, "total": run["total_steps"]},
            "candidates": labels,
            "candidate_ids": [c.id for c in project.candidates],
            "base_rationale": project.criteria,
            "thresholds": limits,
            "finished_at": run["finished_at"],
            "run": {
                "started_at": run["created_at"],
                "lmao_version": run["lmao_version"],
                "warnings": json.loads(run["warnings"]),
                "providers": [
                    {
                        "id": row["id"],
                        "kind": row["kind"],
                        "exposure": row["exposure"],
                        "can_unload": bool(row["can_unload"]),
                        "runtime": {
                            "name": row["runtime_name"],
                            "version": row["runtime_version"],
                        },
                    }
                    for row in providers
                ],
                "models": [
                    {
                        "provider": row["provider_id"],
                        "model": row["model"],
                        "digest": row["digest"],
                        "quantization": row["quantization"],
                        "size_bytes": row["size_bytes"],
                        "memory_bytes": row["memory_bytes"],
                        "vram_bytes": row["vram_bytes"],
                        "n_ctx": row["n_ctx"],
                    }
                    for row in model_rows
                ],
            },
            "settings": {
                "judge": resolved_params(project, judge),
                "candidates": {
                    c.label: resolved_params(project, c) for c in project.candidates
                },
            },
            "questions_results": questions,
            "summary": summary,
            "metrics": metrics,
        }


def _entry(candidate, answer, grade) -> dict:
    """One answer with its grade and timings, flat."""
    text = answer["text"]
    entry = {
        "model_name": candidate.label,
        "candidate_id": candidate.id,
        "provider": candidate.provider,
        "answer_id": answer["id"],
        "answer": text,
        "status": answer["status"],
        "category": None,
        "score": None,
        "comment": "",
        "truncated": bool(answer["truncated"]),
        "done_reason": answer["done_reason"] or "",
        "error": answer["error"],
        "tps": None,
        "cps": None,
        "time_sec": None,
        "tokens": None,
        "chars": None,
        "load_time_sec": None,
        "eval_time_sec": None,
        "total_time_sec": None,
        "judge_provider": None,
        "judge_model": None,
    }
    if answer["status"] != STATUS_GENERATION_ERROR:
        total, load, evaluation = (
            answer["total_sec"],
            answer["load_sec"],
            answer["eval_sec"],
        )
        entry.update(
            tps=answer["tokens_per_second"],
            tokens=answer["output_tokens"],
            chars=len(text),
            # Characters of the cleaned answer per second, not tokens: tokenizers
            # differ between models.
            cps=round(len(text) / evaluation, 2) if evaluation else None,
            # Answer time without the model load.
            time_sec=(
                round(max(total - load, 0), 2)
                if total is not None and load is not None
                else None
            ),
            load_time_sec=load,
            eval_time_sec=evaluation,
            total_time_sec=total,
        )
    if grade is not None:
        entry.update(
            judge_provider=grade["judge_provider"], judge_model=grade["judge_model"]
        )
        if grade["status"] == STATUS_JUDGE_ERROR:
            entry.update(status=STATUS_JUDGE_ERROR, error=grade["error"])
        else:
            entry.update(
                category=grade["category"],
                score=grade["score"],
                comment=grade["comment"],
            )
    return entry
