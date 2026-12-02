"""SQLite state. The `runs` table is the queue: a run row moves
queued -> running -> completed | failed | cancelled, and that row is the source of truth.

Crash-safety rules (the important part):
  * A worker takes a run with an atomic UPDATE ... WHERE status='queued' (claim), which also
    writes a fresh random `claim_token` and a lease expiry.
  * The worker renews the lease with heartbeats. If it dies, the lease expires and the reaper
    takes over the run.
  * Every write a worker makes about a run is fenced: `WHERE id=? AND claim_token=?`. A worker
    that lost its lease (presumed dead, but actually only slow) can't overwrite the result, so
    a run is never finished twice.
"""
import sqlite3
import time
import uuid
from contextlib import contextmanager

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    task_id      TEXT PRIMARY KEY,       -- the task's directory name, e.g. red-cube
    environment  TEXT NOT NULL,
    name         TEXT, description TEXT, difficulty TEXT,
    instruction  TEXT,
    task_toml    TEXT,
    path         TEXT NOT NULL,          -- latest version's directory (generated QA tasks: their bundle)
    updated_at   REAL NOT NULL,
    latest_version INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS task_releases (            -- task versions v1, v2, … (immutable copies on disk)
    task_id      TEXT NOT NULL,
    version      INTEGER NOT NULL,
    path         TEXT NOT NULL,
    content_hash TEXT NOT NULL,          -- change detection only; versions are labelled by number
    stat_key     TEXT NOT NULL,
    instruction  TEXT,
    task_toml    TEXT,
    created_at   REAL NOT NULL,
    PRIMARY KEY (task_id, version)
);
CREATE TABLE IF NOT EXISTS jobs (
    id                  TEXT PRIMARY KEY,
    created_by          TEXT NOT NULL,
    agent               TEXT NOT NULL,
    model               TEXT NOT NULL,
    n_attempts          INTEGER NOT NULL,
    created_at          REAL NOT NULL,
    cancel_requested_at REAL,
    kind                TEXT NOT NULL DEFAULT 'rollout'   -- rollout | qa
);
CREATE TABLE IF NOT EXISTS qa_reports (
    id          TEXT PRIMARY KEY,
    job_id      TEXT NOT NULL REFERENCES jobs(id),       -- first selected job (all of them are in job_ids)
    job_ids     TEXT,                                    -- JSON list of the jobs whose rollouts are QA'd
    task_ids    TEXT NOT NULL,                           -- JSON list
    context     TEXT NOT NULL DEFAULT '',                -- optional user focus, appended to the default procedure
    model       TEXT NOT NULL,
    qa_job_id   TEXT NOT NULL REFERENCES jobs(id),       -- the one-run job that executes the QA agent
    created_by  TEXT NOT NULL,
    created_at  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS qa_task_runs (                -- one QA run (job) per task of a report
    qa_id      TEXT NOT NULL REFERENCES qa_reports(id),
    task_id    TEXT NOT NULL,
    qa_job_id  TEXT NOT NULL REFERENCES jobs(id),
    PRIMARY KEY (qa_id, task_id)
);
CREATE TABLE IF NOT EXISTS runs (
    id               TEXT PRIMARY KEY,
    job_id           TEXT NOT NULL REFERENCES jobs(id),
    task_id          TEXT NOT NULL REFERENCES tasks(task_id),
    task_version     INTEGER NOT NULL DEFAULT 1,   -- the task version this run used
    attempt          INTEGER NOT NULL,   -- 1..n_attempts within the job
    try_no           INTEGER NOT NULL DEFAULT 1,   -- 1 = original, 2+ = retries of the same attempt
    retry_of         TEXT REFERENCES runs(id),
    status           TEXT NOT NULL,      -- queued | running | completed | failed | cancelled
    failure_kind     TEXT,               -- infra | task | timeout (only when status=failed)
    error            TEXT,
    log_tail         TEXT,
    reward           REAL,
    claim_token      TEXT,
    worker_id        TEXT,
    lease_expires_at REAL,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    manual           INTEGER NOT NULL DEFAULT 0,   -- 1 = created by a manual retry (starts a fresh auto-retry budget)
    cost_usd         REAL,               -- agent LLM cost reported by Harbor (excludes the LLM judge)
    input_tokens     INTEGER,
    output_tokens    INTEGER,
    not_before       REAL NOT NULL DEFAULT 0,      -- retry backoff: don't start before this time
    trial_dir        TEXT,
    created_at       REAL NOT NULL,
    started_at       REAL,
    finished_at      REAL
);
CREATE INDEX IF NOT EXISTS runs_queue ON runs(status, not_before, created_at);
CREATE INDEX IF NOT EXISTS runs_job ON runs(job_id);
"""

TERMINAL = ("completed", "failed", "cancelled")


def connect() -> sqlite3.Connection:
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    # check_same_thread=False: FastAPI may open a request's connection in a threadpool thread and use it on the
    # event-loop thread. Safe here because each connection belongs to exactly one request/worker, never shared.
    conn = sqlite3.connect(config.DB_PATH, timeout=30, isolation_level=None, check_same_thread=False)  # autocommit; explicit BEGIN when needed
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")    # web and worker processes read/write concurrently
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init() -> None:
    with connect() as conn:
        _migrate_from_versioned_tasks(conn)
        conn.executescript(SCHEMA)
        if "manual" not in [r[1] for r in conn.execute("PRAGMA table_info(runs)")]:
            conn.execute("ALTER TABLE runs ADD COLUMN manual INTEGER NOT NULL DEFAULT 0")
        if "latest_version" not in [r[1] for r in conn.execute("PRAGMA table_info(tasks)")]:
            conn.execute("ALTER TABLE tasks ADD COLUMN latest_version INTEGER NOT NULL DEFAULT 1")
        run_cols = [r[1] for r in conn.execute("PRAGMA table_info(runs)")]
        if "task_version" not in run_cols:
            conn.execute("ALTER TABLE runs ADD COLUMN task_version INTEGER NOT NULL DEFAULT 1")
        for col, typ in (("cost_usd", "REAL"), ("input_tokens", "INTEGER"), ("output_tokens", "INTEGER")):
            if col not in run_cols:
                conn.execute(f"ALTER TABLE runs ADD COLUMN {col} {typ}")
        if "kind" not in [r[1] for r in conn.execute("PRAGMA table_info(jobs)")]:
            conn.execute("ALTER TABLE jobs ADD COLUMN kind TEXT NOT NULL DEFAULT 'rollout'")
        if "job_ids" not in [r[1] for r in conn.execute("PRAGMA table_info(qa_reports)")]:
            conn.execute("ALTER TABLE qa_reports ADD COLUMN job_ids TEXT")
            conn.execute("UPDATE qa_reports SET job_ids = json_array(job_id) WHERE job_ids IS NULL")
        # reports from before QA ran per task had one QA job covering all their tasks
        conn.execute("INSERT OR IGNORE INTO qa_task_runs(qa_id, task_id, qa_job_id) "
                     "SELECT r.id, t.value, r.qa_job_id FROM qa_reports r, json_each(r.task_ids) t "
                     "WHERE NOT EXISTS (SELECT 1 FROM qa_task_runs x WHERE x.qa_id = r.id)")
        _migrate_add_task_fk(conn)


def _runs_has_task_fk(conn) -> bool:
    return any(r["table"] == "tasks" for r in conn.execute("PRAGMA foreign_key_list(runs)"))


def _migrate_add_task_fk(conn) -> None:
    """Databases created before runs.task_id was a foreign key: rebuild `runs` with the constraint (SQLite can't
    ALTER a constraint in). Follows SQLite's documented procedure: foreign keys off, then in one transaction create
    the new table, copy every row, drop the old one, rename. Idempotent and safe if web and worker start together
    (the write lock + re-check means exactly one of them does it). Rows are copied unchecked because on a database
    migrating from the versioned schema the tasks table is still empty until the web process registers tasks a
    moment later; new inserts are enforced from then on."""
    if _runs_has_task_fk(conn):
        return
    runs_sql = SCHEMA[SCHEMA.index("CREATE TABLE IF NOT EXISTS runs ("):]
    runs_sql = runs_sql[:runs_sql.index(");") + 2].replace("CREATE TABLE IF NOT EXISTS runs (", "CREATE TABLE runs_new (")
    conn.execute("PRAGMA foreign_keys=OFF")  # must be set outside a transaction
    try:
        with tx(conn):
            if _runs_has_task_fk(conn):  # another process migrated while we waited for the lock
                return
            cols = [r[1] for r in conn.execute("PRAGMA table_info(runs)")]
            conn.execute(runs_sql)
            conn.execute(f"INSERT INTO runs_new ({', '.join(cols)}) SELECT {', '.join(cols)} FROM runs")
            conn.execute("DROP TABLE runs")
            conn.execute("ALTER TABLE runs_new RENAME TO runs")
            conn.execute("CREATE INDEX IF NOT EXISTS runs_queue ON runs(status, not_before, created_at)")
            conn.execute("CREATE INDEX IF NOT EXISTS runs_job ON runs(job_id)")
    finally:
        conn.execute("PRAGMA foreign_keys=ON")


def _migrate_from_versioned_tasks(conn) -> None:
    """One-time migration for databases created when tasks were versioned by content hash: drop the version
    bookkeeping, keep every job and run. Tasks are re-registered from disk at startup. No-op on new databases."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='task_versions'").fetchone():
        return
    conn.execute("DROP TABLE task_versions")
    conn.execute("DROP TABLE IF EXISTS tasks")
    cols = [r[1] for r in conn.execute("PRAGMA table_info(runs)")]
    if "task_version" in cols:
        conn.execute("ALTER TABLE runs DROP COLUMN task_version")


@contextmanager
def tx(conn: sqlite3.Connection):
    """BEGIN IMMEDIATE takes the write lock up front, so read-then-write is atomic across processes."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def new_id() -> str:
    return uuid.uuid4().hex[:12]


# ---------- jobs ----------

def create_job(conn, *, created_by: str, agent: str, model: str, task_ids: list[str], n_attempts: int,
               kind: str = "rollout", task_versions: dict | None = None) -> str:
    """One job row + tasks x attempts run rows, all in one transaction (never half-created)."""
    now = time.time()
    job_id = new_id()
    with tx(conn):
        chosen = {}
        for t in task_ids:
            row = conn.execute("SELECT latest_version, environment FROM tasks WHERE task_id=?", (t,)).fetchone()
            if not row:
                raise ValueError(f"unknown task id: {t}")
            v = int((task_versions or {}).get(t) or row["latest_version"])   # default: latest version
            if row["environment"] != "qa" and not conn.execute(
                    "SELECT 1 FROM task_releases WHERE task_id=? AND version=?", (t, v)).fetchone():
                raise ValueError(f"unknown version {v} of task {t}")
            chosen[t] = v
        conn.execute("INSERT INTO jobs(id, created_by, agent, model, n_attempts, created_at, kind) VALUES (?,?,?,?,?,?,?)",
                     (job_id, created_by, agent, model, n_attempts, now, kind))
        for t in task_ids:
            for a in range(1, n_attempts + 1):
                conn.execute("INSERT INTO runs(id, job_id, task_id, task_version, attempt, status, created_at) "
                             "VALUES (?,?,?,?,?, 'queued', ?)", (new_id(), job_id, t, chosen[t], a, now))
    return job_id


def cancel_job(conn, job_id: str) -> None:
    """Idempotent. Queued runs are cancelled right here, so they can never start. Running runs get a flag;
    the worker that owns each one sees it on its next heartbeat, destroys the sandbox and marks it cancelled.
    If that worker is dead, the reaper does it when the lease expires."""
    now = time.time()
    with tx(conn):
        conn.execute("UPDATE jobs SET cancel_requested_at=COALESCE(cancel_requested_at, ?) WHERE id=?", (now, job_id))
        conn.execute("UPDATE runs SET status='cancelled', error='cancelled before start', finished_at=? "
                     "WHERE job_id=? AND status='queued'", (now, job_id))
        conn.execute("UPDATE runs SET cancel_requested=1 WHERE job_id=? AND status='running'", (job_id,))


def job_summary(runs: list[sqlite3.Row], cancel_requested: bool) -> dict:
    """Overall status and counts. Each (task, attempt) counts once, using its latest try."""
    latest: dict[tuple, sqlite3.Row] = {}
    for r in runs:
        k = (r["task_id"], r["attempt"])
        if k not in latest or r["try_no"] > latest[k]["try_no"]:
            latest[k] = r
    eff = list(latest.values())
    counts: dict[str, int] = {}
    for r in eff:
        key = r["status"] if r["status"] != "failed" else f"failed:{r['failure_kind'] or 'unknown'}"
        counts[key] = counts.get(key, 0) + 1
    active = sum(1 for r in eff if r["status"] in ("queued", "running"))
    if active:
        status = "cancelling" if cancel_requested else ("running" if any(r["status"] == "running" for r in eff) else "queued")
    else:
        status = "cancelled" if cancel_requested else "completed"
    # Graded outcomes: completed runs, plus agent timeouts, which (like any rollout) are graded on what the agent left
    # behind; a timeout with no grade counts as 0. Infra/task failures and cancellations have no grade.
    graded = [r for r in eff if r["status"] == "completed" or (r["status"] == "failed" and r["failure_kind"] == "timeout")]
    rewards = [r["reward"] if r["reward"] is not None else 0.0 for r in graded]
    return {
        "status": status,
        "counts": counts,
        "n_attempts_total": len(eff),
        "n_rows": len(runs),
        "mean_reward": round(sum(rewards) / len(rewards), 4) if rewards else None,
        "pass_rate": round(sum(1 for x in rewards if x >= 1.0) / len(eff), 4) if eff else None,
    }


# ---------- worker side ----------

def claim_next(conn, worker_id: str):
    """Atomically take the oldest runnable queued run. Returns the row (with its new claim_token) or None."""
    now = time.time()
    token = uuid.uuid4().hex
    with tx(conn):
        row = conn.execute("SELECT id FROM runs WHERE status='queued' AND not_before<=? "
                           "ORDER BY created_at, attempt LIMIT 1", (now,)).fetchone()
        if not row:
            return None
        conn.execute("UPDATE runs SET status='running', claim_token=?, worker_id=?, lease_expires_at=?, started_at=? "
                     "WHERE id=? AND status='queued'",
                     (token, worker_id, now + config.LEASE_SECONDS, now, row["id"]))
    return conn.execute("SELECT * FROM runs WHERE id=?", (row["id"],)).fetchone()


def heartbeat(conn, run_id: str, token: str) -> sqlite3.Row | None:
    """Extend the lease. Returns the current row, or None if we no longer own the run (lease was taken over)."""
    cur = conn.execute("UPDATE runs SET lease_expires_at=? WHERE id=? AND claim_token=? AND status='running'",
                       (time.time() + config.LEASE_SECONDS, run_id, token))
    if cur.rowcount == 0:
        return None
    return conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()


def finish(conn, run_id: str, token: str, *, status: str, failure_kind=None, error=None,
           log_tail=None, reward=None, trial_dir=None) -> bool:
    """Fenced write of the terminal state. False means another actor already finished/took over this run."""
    cur = conn.execute(
        "UPDATE runs SET status=?, failure_kind=?, error=?, log_tail=?, reward=?, trial_dir=COALESCE(?, trial_dir), "
        "finished_at=?, lease_expires_at=NULL WHERE id=? AND claim_token=? AND status='running'",
        (status, failure_kind, error, log_tail, reward, trial_dir, time.time(), run_id, token))
    return cur.rowcount == 1


def expired_runs(conn) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM runs WHERE status='running' AND lease_expires_at < ?", (time.time(),)).fetchall()


def enqueue_retry(conn, run: sqlite3.Row, *, delay_sec: float) -> str:
    """A retry is a NEW row linked to the original via retry_of, so the original failure stays on record."""
    rid = new_id()
    conn.execute("INSERT INTO runs(id, job_id, task_id, task_version, attempt, try_no, retry_of, status, not_before, created_at) "
                 "VALUES (?,?,?,?,?,?,?, 'queued', ?, ?)",
                 (rid, run["job_id"], run["task_id"], run["task_version"], run["attempt"], run["try_no"] + 1,
                  run["id"], time.time() + delay_sec, time.time()))
    return rid


def manual_retry(conn, run_id: str) -> str:
    """User-requested retry of a finished run. Creates a new linked row (the original stays on record).
    Manual retries are never capped, and each one starts a fresh automatic-retry budget.
    Only the latest try of an attempt can be retried, so a double-click can't create two retries.
    Raises LookupError (no such run) or ValueError (not retryable)."""
    with tx(conn):
        run = conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        if not run:
            raise LookupError("run not found")
        if run["status"] not in TERMINAL:
            raise ValueError(f"run is {run['status']}; only completed/failed/cancelled runs can be retried")
        latest = conn.execute("SELECT MAX(try_no) FROM runs WHERE job_id=? AND task_id=? AND attempt=?",
                              (run["job_id"], run["task_id"], run["attempt"])).fetchone()[0]
        if run["try_no"] != latest:
            raise ValueError(f"a newer try (#{latest}) of this attempt already exists; retry that one instead")
        # Explicitly retrying inside a cancelled job re-activates it (otherwise it would show "cancelling" forever).
        conn.execute("UPDATE jobs SET cancel_requested_at=NULL WHERE id=?", (run["job_id"],))
        new = enqueue_retry(conn, run, delay_sec=0)
        conn.execute("UPDATE runs SET manual=1 WHERE id=?", (new,))
        return new


def record_usage(conn, run_id: str, trial_dir) -> None:
    """Store the agent's token usage and cost from Harbor's result.json (written for finished trials)."""
    import json
    from pathlib import Path
    if not trial_dir:
        return
    try:
        ar = json.loads((Path(trial_dir) / "result.json").read_text()).get("agent_result") or {}
    except (OSError, ValueError):
        return
    conn.execute("UPDATE runs SET cost_usd=?, input_tokens=?, output_tokens=? WHERE id=?",
                 (ar.get("cost_usd"), ar.get("n_input_tokens"), ar.get("n_output_tokens"), run_id))


def backfill_usage(conn) -> int:
    """Fill usage for finished runs recorded before usage was stored. Idempotent."""
    rows = conn.execute("SELECT id, trial_dir FROM runs WHERE cost_usd IS NULL AND trial_dir IS NOT NULL "
                        "AND status IN ('completed','failed','cancelled')").fetchall()
    for r in rows:
        record_usage(conn, r["id"], r["trial_dir"])
    return len(rows)
