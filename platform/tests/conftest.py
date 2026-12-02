import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """Fresh data dir + config for each test; fake harbor first on PATH; local env type (no Daytona calls)."""
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HARBOR_ENV_TYPE", "docker")
    monkeypatch.setenv("PATH", f"{ROOT / 'tests' / 'fake_bin'}{os.pathsep}{os.environ['PATH']}")
    import importlib
    from app import config, db, tasks, worker
    for m in (config, db, tasks, worker):
        importlib.reload(m)
    # one small task, so tests don't hash the real 330 MB bundles
    src = tmp_path / "tasks" / "t1"
    (src / "tests").mkdir(parents=True)
    (src / "task.toml").write_text('[task]\nname="t1"\n[agent]\ntimeout_sec=60\n[verifier]\ntimeout_sec=60\n[environment]\nbuild_timeout_sec=60\n')
    (src / "instruction.md").write_text("do it")
    (src / "tests" / "test.sh").write_text("echo 1")
    monkeypatch.setattr(config, "TASKS_SOURCE_DIR", tmp_path / "tasks")
    db.init()
    tasks.sync_from_source()
    return type("Env", (), {"config": config, "db": db, "tasks": tasks, "worker": worker, "src": src})
