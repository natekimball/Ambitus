"""Task hosting with versions.

Each task is addressed by its ID (directory name, e.g. `red-cube`). Versions are sequential (`v1`, `v2`, …) and created
automatically: at startup each source task directory is compared with its latest stored version, and if its contents
changed, the new contents are stored as the next version. Each version is an immutable copy under
TASK_STORE/<task_id>/v<n>/, stored once. Jobs default to the latest version and may pick an older one; every run
records the version it ran, so results always say which task files produced them.
"""
import hashlib
import shutil
import time
import tomllib
from pathlib import Path

from . import config, db


def _stat_key(task_dir: Path) -> str:
    """Cheap fingerprint (paths, sizes, mtimes): if unchanged, skip hashing the contents."""
    h = hashlib.sha256()
    for p in sorted(task_dir.rglob("*")):
        if p.is_file():
            st = p.stat()
            h.update(f"{p.relative_to(task_dir)}\0{st.st_size}\0{st.st_mtime_ns}\n".encode())
    return h.hexdigest()


def _content_hash(task_dir: Path) -> str:
    """Change detection only (versions are labelled v1, v2, …, not by hash)."""
    h = hashlib.sha256()
    for p in sorted(task_dir.rglob("*")):
        if p.is_file():
            h.update(str(p.relative_to(task_dir)).encode() + b"\0")
            with open(p, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
    return h.hexdigest()


def register_task(conn, task_dir: Path, environment: str) -> tuple[str, int, bool]:
    """Ensure the task's current contents are stored as a version. Returns (task_id, latest version, created)."""
    task_id = task_dir.name
    latest = conn.execute("SELECT * FROM task_releases WHERE task_id=? ORDER BY version DESC LIMIT 1", (task_id,)).fetchone()
    stat_key = _stat_key(task_dir)
    created = False
    if latest and latest["stat_key"] == stat_key:
        version = latest["version"]
    else:
        content = _content_hash(task_dir)
        if latest and latest["content_hash"] == content:      # e.g. files touched but not changed
            conn.execute("UPDATE task_releases SET stat_key=? WHERE task_id=? AND version=?",
                         (stat_key, task_id, latest["version"]))
            version = latest["version"]
        else:
            version = (latest["version"] + 1) if latest else 1
            dest = config.TASK_STORE / task_id / f"v{version}"
            tmp = dest.with_name(dest.name + ".tmp")
            shutil.rmtree(tmp, ignore_errors=True)
            shutil.copytree(task_dir, tmp)
            shutil.rmtree(dest, ignore_errors=True)
            tmp.rename(dest)  # atomic: never a half-copied version under the real name
            conn.execute("INSERT INTO task_releases(task_id, version, path, content_hash, stat_key, instruction, task_toml, created_at) "
                         "VALUES (?,?,?,?,?,?,?,?)",
                         (task_id, version, str(dest), content, stat_key, (task_dir / "instruction.md").read_text(),
                          (task_dir / "task.toml").read_text(), time.time()))
            created = True
    rel = conn.execute("SELECT * FROM task_releases WHERE task_id=? AND version=?", (task_id, version)).fetchone()
    meta = tomllib.loads(rel["task_toml"])
    conn.execute(
        "INSERT INTO tasks(task_id, environment, name, description, difficulty, instruction, task_toml, path, updated_at, latest_version) "
        "VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(task_id) DO UPDATE SET environment=excluded.environment, "
        "name=excluded.name, description=excluded.description, difficulty=excluded.difficulty, "
        "instruction=excluded.instruction, task_toml=excluded.task_toml, path=excluded.path, updated_at=excluded.updated_at, "
        "latest_version=excluded.latest_version",
        (task_id, environment, meta.get("task", {}).get("name", task_id), meta.get("task", {}).get("description", ""),
         meta.get("metadata", {}).get("difficulty", ""), rel["instruction"], rel["task_toml"], rel["path"], time.time(), version))
    return task_id, version, created


def sync_from_source() -> list[tuple[str, int, bool]]:
    src = config.TASKS_SOURCE_DIR
    if not src.exists():
        return []
    with db.connect() as conn:
        return [register_task(conn, d, config.ENVIRONMENT_NAME)
                for d in sorted(p for p in src.iterdir() if (p / "task.toml").exists())]


def versions(conn, task_id: str) -> list[int]:
    return [r[0] for r in conn.execute("SELECT version FROM task_releases WHERE task_id=? ORDER BY version", (task_id,))]


def resolve(conn, task_id: str, version: int | None):
    """(path, task_toml) for a task version; generated tasks (QA) have no versions and use their own row."""
    if version is not None:
        rel = conn.execute("SELECT path, task_toml FROM task_releases WHERE task_id=? AND version=?", (task_id, version)).fetchone()
        if rel:
            return rel["path"], rel["task_toml"]
    row = conn.execute("SELECT path, task_toml FROM tasks WHERE task_id=?", (task_id,)).fetchone()
    return row["path"], row["task_toml"]


def task_timeouts(task_toml: str) -> dict:
    m = tomllib.loads(task_toml)
    return {
        "build": float(m.get("environment", {}).get("build_timeout_sec", 1200)),
        "agent": float(m.get("agent", {}).get("timeout_sec", 3600)),
        "verifier": float(m.get("verifier", {}).get("timeout_sec", 1200)),
    }

