"""Task hosting.

Tasks are static: each lives in TASKS_SOURCE_DIR/<task_id>/ (shipped inside the image) and is addressed by that
directory name, e.g. `red-cube`. At startup we register every task in the `tasks` table (ID, metadata, instruction,
task.toml, path) so the UI and API can list them and jobs can reference them by ID. Runs point Harbor straight at
the task's directory.
"""
import time
import tomllib
from pathlib import Path

from . import config, db


def register_task(conn, task_dir: Path, environment: str) -> str:
    """Insert or refresh one task's row. Idempotent, so it's safe on every boot."""
    task_id = task_dir.name
    toml_text = (task_dir / "task.toml").read_text()
    meta = tomllib.loads(toml_text)
    conn.execute(
        "INSERT INTO tasks(task_id, environment, name, description, difficulty, instruction, task_toml, path, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(task_id) DO UPDATE SET environment=excluded.environment, "
        "name=excluded.name, description=excluded.description, difficulty=excluded.difficulty, "
        "instruction=excluded.instruction, task_toml=excluded.task_toml, path=excluded.path, updated_at=excluded.updated_at",
        (task_id, environment, meta.get("task", {}).get("name", task_id), meta.get("task", {}).get("description", ""),
         meta.get("metadata", {}).get("difficulty", ""), (task_dir / "instruction.md").read_text(), toml_text,
         str(task_dir.resolve()), time.time()))
    return task_id


def sync_from_source() -> list[str]:
    src = config.TASKS_SOURCE_DIR
    if not src.exists():
        return []
    with db.connect() as conn:
        return [register_task(conn, d, config.ENVIRONMENT_NAME)
                for d in sorted(p for p in src.iterdir() if (p / "task.toml").exists())]


def task_timeouts(task_toml: str) -> dict:
    m = tomllib.loads(task_toml)
    return {
        "build": float(m.get("environment", {}).get("build_timeout_sec", 1200)),
        "agent": float(m.get("agent", {}).get("timeout_sec", 3600)),
        "verifier": float(m.get("verifier", {}).get("timeout_sec", 1200)),
    }
