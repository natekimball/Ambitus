"""Core guarantees of the platform, tested without Daytona or LLM calls (fake `harbor` in tests/fake_bin)."""
import asyncio
import threading
import time

import pytest


def make_job(e, n_attempts=1, agent="oracle"):
    c = e.db.connect()
    jid = e.db.create_job(c, created_by="t@ambitus.ai", agent=agent, model="oracle", task_ids=["t1"], n_attempts=n_attempts)
    return c, jid


def runs(c, jid):
    return c.execute("SELECT * FROM runs WHERE job_id=? ORDER BY attempt, try_no", (jid,)).fetchall()


async def execute_one(e, w):
    run = e.db.claim_next(w.conn, w.id)
    assert run is not None
    await w.execute(run)
    return run


# ---------------- queue / claim / fencing ----------------

def test_create_job_makes_tasks_x_attempts_runs(env):
    c, jid = make_job(env, n_attempts=3)
    rs = runs(c, jid)
    assert len(rs) == 3 and {r["status"] for r in rs} == {"queued"} and {r["task_id"] for r in rs} == {"t1"}
    assert [r["attempt"] for r in rs] == [1, 2, 3]


def test_unknown_task_creates_nothing(env):
    c = env.db.connect()
    with pytest.raises(ValueError):
        env.db.create_job(c, created_by="x", agent="oracle", model="oracle", task_ids=["t1", "nope"], n_attempts=2)
    assert c.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0  # transaction rolled back entirely
    assert c.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0


def test_concurrent_claims_never_take_the_same_run(env):
    c, jid = make_job(env, n_attempts=10)
    claimed, lock = [], threading.Lock()

    def claimer(i):
        conn = env.db.connect()
        while (r := env.db.claim_next(conn, f"w{i}")) is not None:
            with lock:
                claimed.append(r["id"])

    threads = [threading.Thread(target=claimer, args=(i,)) for i in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(claimed) == 10 and len(set(claimed)) == 10


def test_fenced_finish_rejects_stale_token(env):
    c, jid = make_job(env)
    run = env.db.claim_next(c, "w1")
    assert env.db.finish(c, run["id"], "wrong-token", status="completed", reward=1.0) is False
    assert env.db.finish(c, run["id"], run["claim_token"], status="completed", reward=1.0) is True
    assert env.db.finish(c, run["id"], run["claim_token"], status="failed") is False  # already terminal


def test_retry_backoff_respected_by_claim(env):
    c, jid = make_job(env)
    run = env.db.claim_next(c, "w1")
    env.db.finish(c, run["id"], run["claim_token"], status="failed", failure_kind="infra")
    env.db.enqueue_retry(c, run, delay_sec=60)
    assert env.db.claim_next(c, "w1") is None  # not before its backoff


# ---------------- cancel ----------------

def test_cancel_is_idempotent_and_queued_runs_never_start(env):
    c, jid = make_job(env, n_attempts=3)
    running = env.db.claim_next(c, "w1")
    env.db.cancel_job(c, jid)
    first = c.execute("SELECT cancel_requested_at FROM jobs WHERE id=?", (jid,)).fetchone()[0]
    env.db.cancel_job(c, jid)  # again
    assert c.execute("SELECT cancel_requested_at FROM jobs WHERE id=?", (jid,)).fetchone()[0] == first
    rs = {r["id"]: r for r in runs(c, jid)}
    assert rs[running["id"]]["status"] == "running" and rs[running["id"]]["cancel_requested"] == 1
    assert sum(1 for r in rs.values() if r["status"] == "cancelled") == 2
    assert env.db.claim_next(c, "w1") is None


# ---------------- worker execution paths (fake harbor) ----------------

@pytest.mark.asyncio
async def test_success_records_reward(env, monkeypatch):
    monkeypatch.setenv("FAKE_REWARD", "0.75")
    c, jid = make_job(env)
    w = env.worker.Worker()
    await execute_one(env, w)
    r = runs(c, jid)[0]
    assert r["status"] == "completed" and r["reward"] == 0.75 and r["trial_dir"]


@pytest.mark.asyncio
async def test_reward_zero_is_a_result_not_a_failure(env, monkeypatch):
    monkeypatch.setenv("FAKE_REWARD", "0")
    c, jid = make_job(env)
    await execute_one(env, env.worker.Worker())
    r = runs(c, jid)
    assert len(r) == 1 and r[0]["status"] == "completed" and r[0]["reward"] == 0.0


@pytest.mark.asyncio
async def test_harbor_crash_is_infra_and_retried(env, monkeypatch):
    monkeypatch.setenv("FAKE_HARBOR_MODE", "crash")
    c, jid = make_job(env)
    await execute_one(env, env.worker.Worker())
    r = runs(c, jid)
    assert r[0]["status"] == "failed" and r[0]["failure_kind"] == "infra" and "without writing result.json" in r[0]["error"]
    assert "boom" in r[0]["log_tail"]                       # the reason is visible, not just in server logs
    assert len(r) == 2 and r[1]["retry_of"] == r[0]["id"] and r[1]["status"] == "queued"


@pytest.mark.asyncio
@pytest.mark.parametrize("exc,kind,retried", [
    ("AgentTimeoutError", "timeout", False),
    ("VerifierTimeoutError", "task", False),
    ("AgentSetupTimeoutError", "infra", True),
    ("EnvironmentStartTimeoutError", "infra", True),
    ("SandboxBuildFailedError", "task", False),
    ("RewardFileNotFoundError", "task", False),
    ("ApiKeyRejectedError", "infra", False),
    ("SandboxTransportError", "infra", True),
    ("SomethingNobodyExpected", "infra", True),
    ("NonZeroAgentExitCodeError|Oracle solution exited with code 137", "task", False),
    ("NonZeroAgentExitCodeError|Agent exited with code 1", "infra", True),
])
async def test_failure_classification(env, monkeypatch, exc, kind, retried):
    monkeypatch.setenv("FAKE_HARBOR_MODE", f"exc:{exc}")
    c, jid = make_job(env)
    await execute_one(env, env.worker.Worker())
    r = runs(c, jid)
    assert r[0]["status"] == "failed" and r[0]["failure_kind"] == kind and exc.split("|")[0] in r[0]["error"]
    assert (len(r) == 2) == retried


@pytest.mark.asyncio
async def test_infra_retries_capped(env, monkeypatch):
    monkeypatch.setenv("FAKE_HARBOR_MODE", "crash")
    monkeypatch.setattr(env.worker, "RETRY_BACKOFF_SEC", 0)
    c, jid = make_job(env)
    w = env.worker.Worker()
    for _ in range(5):
        run = env.db.claim_next(w.conn, w.id)
        if run is None:
            break
        await w.execute(run)
    r = runs(c, jid)
    assert [x["try_no"] for x in r] == [1, 2, 3]  # original + MAX_AUTO_RETRIES(2)
    assert all(x["status"] == "failed" for x in r)


@pytest.mark.asyncio
async def test_platform_deadline_kills_hung_harbor(env, monkeypatch):
    monkeypatch.setenv("FAKE_HARBOR_MODE", "hang")
    monkeypatch.setattr(env.config, "RUN_DEADLINE_SLACK_SEC", -178)  # task timeouts sum to 180s -> 2s deadline
    c, jid = make_job(env)
    t0 = time.time()
    await execute_one(env, env.worker.Worker())
    r = runs(c, jid)
    assert r[0]["status"] == "failed" and r[0]["failure_kind"] == "infra" and "platform deadline" in r[0]["error"]
    assert len(r) == 2 and r[1]["retry_of"] == r[0]["id"]  # a hung harbor is infrastructure: retried
    assert time.time() - t0 < 30


@pytest.mark.asyncio
async def test_cancel_while_running_stops_harbor_and_keeps_partial_artifacts(env, monkeypatch):
    monkeypatch.setenv("FAKE_HARBOR_MODE", "hang")
    c, jid = make_job(env)
    w = env.worker.Worker()
    run = env.db.claim_next(w.conn, w.id)
    task = asyncio.create_task(w.execute(run))
    await asyncio.sleep(1.5)
    env.db.cancel_job(c, jid)
    t0 = time.time()
    await asyncio.wait_for(task, 30)
    r = runs(c, jid)
    assert r[0]["status"] == "cancelled" and len(r) == 1      # cancelled, not failed, and no retry
    assert time.time() - t0 < 10                              # noticed within the ~2s poll + SIGINT handling
    assert r[0]["trial_dir"] and "partial transcript" in open(r[0]["trial_dir"] + "/agent/oracle.txt").read()


@pytest.mark.asyncio
async def test_lost_lease_writes_nothing(env, monkeypatch):
    monkeypatch.setenv("FAKE_HARBOR_MODE", "hang")
    c, jid = make_job(env)
    w = env.worker.Worker()
    run = env.db.claim_next(w.conn, w.id)
    task = asyncio.create_task(w.execute(run))
    await asyncio.sleep(1.5)
    c.execute("UPDATE runs SET claim_token='stolen' WHERE id=?", (run["id"],))  # someone else took it over
    await asyncio.wait_for(task, 30)
    r = runs(c, jid)[0]
    assert r["status"] == "running" and r["claim_token"] == "stolen"  # untouched by the old owner


@pytest.mark.asyncio
async def test_shutdown_requeues_without_using_retry_budget(env, monkeypatch):
    monkeypatch.setenv("FAKE_HARBOR_MODE", "hang")
    c, jid = make_job(env)
    w = env.worker.Worker()
    run = env.db.claim_next(w.conn, w.id)
    task = asyncio.create_task(w.execute(run))
    await asyncio.sleep(1.5)
    w.shutting_down.set()
    await asyncio.wait_for(task, 30)
    r = runs(c, jid)
    assert r[0]["status"] == "failed" and r[0]["error"].startswith("worker shut down")
    assert r[1]["status"] == "queued" and r[1]["not_before"] <= time.time() + 1  # immediate requeue
    assert w._budget_used(r[1]) == 0


@pytest.mark.asyncio
async def test_total_tries_hard_cap(env, monkeypatch):
    monkeypatch.setenv("FAKE_HARBOR_MODE", "hang")
    c, jid = make_job(env)
    for _ in range(10):
        w = env.worker.Worker()
        run = env.db.claim_next(w.conn, w.id)
        if run is None:
            break
        task = asyncio.create_task(w.execute(run))
        await asyncio.sleep(1.2)
        w.shutting_down.set()
        await asyncio.wait_for(task, 30)
    assert len(runs(c, jid)) == env.worker.MAX_TOTAL_TRIES


# ---------------- reaper (crash recovery) ----------------

@pytest.mark.asyncio
async def test_reaper_recovers_dead_workers_run(env):
    c, jid = make_job(env)
    run = env.db.claim_next(c, "dead-worker")
    c.execute("UPDATE runs SET lease_expires_at=? WHERE id=?", (time.time() - 1, run["id"]))
    w = env.worker.Worker()
    for r in env.db.expired_runs(w.conn):
        await w.reap(r)
    rs = runs(c, jid)
    assert rs[0]["status"] == "failed" and rs[0]["failure_kind"] == "infra" and "worker lost" in rs[0]["error"]
    assert rs[1]["retry_of"] == rs[0]["id"] and rs[1]["status"] == "queued"
    # the dead worker coming back can't overwrite the reaped result
    assert env.db.finish(c, run["id"], run["claim_token"], status="completed", reward=1.0) is False


@pytest.mark.asyncio
async def test_reaper_honours_cancel_and_does_not_retry(env):
    c, jid = make_job(env)
    run = env.db.claim_next(c, "dead-worker")
    env.db.cancel_job(c, jid)
    c.execute("UPDATE runs SET lease_expires_at=? WHERE id=?", (time.time() - 1, run["id"]))
    w = env.worker.Worker()
    for r in env.db.expired_runs(w.conn):
        await w.reap(r)
    rs = runs(c, jid)
    assert len(rs) == 1 and rs[0]["status"] == "cancelled"


# ---------------- summary, manual retry ----------------

def test_job_summary_counts_latest_try_once(env):
    c, jid = make_job(env, n_attempts=2)
    a, b = runs(c, jid)
    for r in (a, b):
        r = env.db.claim_next(c, "w")
    a, b = runs(c, jid)
    env.db.finish(c, a["id"], a["claim_token"], status="failed", failure_kind="infra")
    retry_id = env.db.enqueue_retry(c, a, delay_sec=0)
    env.db.finish(c, b["id"], b["claim_token"], status="completed", reward=1.0)
    r2 = env.db.claim_next(c, "w")
    env.db.finish(c, r2["id"], r2["claim_token"], status="completed", reward=0.5)
    s = env.db.job_summary(runs(c, jid), False)
    assert s["status"] == "completed" and s["n_attempts_total"] == 2 and s["n_rows"] == 3
    assert s["counts"] == {"completed": 2} and s["mean_reward"] == 0.75 and s["pass_rate"] == 0.5


def test_manual_retry_rules(env):
    c, jid = make_job(env)
    r = runs(c, jid)[0]
    with pytest.raises(ValueError):
        env.db.manual_retry(c, r["id"])  # queued: not terminal
    env.db.cancel_job(c, jid)
    new = env.db.manual_retry(c, r["id"])
    assert c.execute("SELECT retry_of, try_no FROM runs WHERE id=?", (new,)).fetchone()[:] == (r["id"], 2)
    assert c.execute("SELECT cancel_requested_at FROM jobs WHERE id=?", (jid,)).fetchone()[0] is None
    with pytest.raises(ValueError):
        env.db.manual_retry(c, r["id"])  # double click: no longer the latest try
    with pytest.raises(LookupError):
        env.db.manual_retry(c, "nope")



# ---------------- web: auth and safety ----------------

@pytest.fixture()
def client(env, monkeypatch):
    monkeypatch.setenv("API_TOKENS", "tok")
    import importlib
    from app import config, web
    importlib.reload(config)
    monkeypatch.setattr(config, "TASKS_SOURCE_DIR", env.src.parent)
    importlib.reload(web)
    from fastapi.testclient import TestClient
    with TestClient(web.app) as cl:
        yield cl, config


def test_email_allowlist(client):
    _, config = client
    assert config.email_allowed("someone@ambitus.ai")
    assert config.email_allowed("NateKimball1@gmail.com")
    assert not config.email_allowed("someone@gmail.com")
    assert not config.email_allowed("x@ambitus.ai.evil.com")
    assert not config.email_allowed("x@notambitus.ai")


def test_api_requires_auth_and_ui_redirects(client):
    cl, _ = client
    assert cl.get("/api/jobs").status_code == 401
    assert cl.get("/api/jobs", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert cl.get("/api/jobs", headers={"Authorization": "Bearer tok"}).status_code == 200
    r = cl.get("/jobs", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")
    assert cl.post("/auth/dev", data={"email": "a@ambitus.ai"}).status_code == 404  # dev login off by default


def test_api_job_lifecycle_and_validation(client):
    cl, _ = client
    h = {"Authorization": "Bearer tok"}
    assert cl.post("/api/jobs", json={"task_ids": ["t1"], "model": "oracle", "n_attempts": 11}, headers=h).status_code == 422
    assert cl.post("/api/jobs", json={"task_ids": [], "model": "oracle"}, headers=h).status_code == 400
    assert cl.post("/api/jobs", json={"task_ids": ["nope"], "model": "oracle"}, headers=h).status_code == 400
    assert cl.post("/api/jobs", json={"task_ids": ["t1"], "model": "gpt-9"}, headers=h).status_code == 400
    j = cl.post("/api/jobs", json={"task_ids": ["t1"], "model": "oracle", "n_attempts": 2}, headers=h).json()
    assert j["status"] == "queued" and len(j["runs"]) == 2
    assert cl.post(f"/api/jobs/{j['id']}/cancel", headers=h).json()["status"] == "cancelled"
    assert cl.post(f"/api/jobs/{j['id']}/cancel", headers=h).json()["status"] == "cancelled"  # idempotent
    rid = j["runs"][0]["id"]
    assert cl.get(f"/api/runs/{rid}/transcript", headers=h).status_code == 404  # none yet
    assert cl.post(f"/api/runs/{rid}/retry", headers=h).status_code == 201


def test_artifact_path_traversal_blocked(client, env):
    cl, config = client
    c, jid = make_job(env)
    rid = runs(c, jid)[0]["id"]
    trial = env.config.RUNS_DIR / rid / "t"
    trial.mkdir(parents=True)
    (trial / "ok.txt").write_text("fine")
    c.execute("UPDATE runs SET trial_dir=? WHERE id=?", (str(trial), rid))
    config.DEV_LOGIN = True
    cl.post("/auth/dev", data={"email": "a@ambitus.ai"})
    assert cl.get(f"/runs/{rid}/files/ok.txt").text == "fine"
    for bad in ("../../../platform.db", "..%2F..%2F..%2Fplatform.db", "%2e%2e/%2e%2e/%2e%2e/platform.db"):
        assert cl.get(f"/runs/{rid}/files/{bad}").status_code == 404


def test_run_page_shows_criterion_text(client, env):
    """The grader table shows the rubric sentence, from the report when present and from the task rubric otherwise."""
    import json as _j
    from pathlib import Path
    cl, config = client
    c, jid = make_job(env)
    rid = runs(c, jid)[0]["id"]
    trial = env.config.RUNS_DIR / rid / "t"
    (trial / "verifier").mkdir(parents=True)
    (trial / "verifier" / "report.json").write_text(_j.dumps({"reward": 0.5, "results": [
        {"id": "knife_order", "kind": "visual", "weight": 2, "passed": False, "text": "right-to-left carving, bread, chef, paring", "note": "tips"},
        {"id": "named_objects", "kind": "programmatic", "weight": 1, "passed": True, "note": "missing=[]"},
    ]}))
    path = c.execute("SELECT path FROM tasks WHERE task_id='t1'").fetchone()["path"]
    (Path(path) / "tests").mkdir(exist_ok=True)
    (Path(path) / "tests" / "rubric.json").write_text(_j.dumps({"criteria": [
        {"id": "named_objects", "text": "Objects magnetic_board and the four knives exist"},
    ]}))
    c.execute("UPDATE runs SET trial_dir=?, status='completed', reward=0.5 WHERE id=?", (str(trial), rid))
    config.DEV_LOGIN = True
    cl.post("/auth/dev", data={"email": "a@ambitus.ai"})
    page = cl.get(f"/runs/{rid}").text
    assert "right-to-left carving, bread, chef, paring" in page
    assert "Objects magnetic_board and the four knives exist" in page
    api = cl.get(f"/runs/{rid}", headers={"Authorization": "Bearer tok"}).json()
    by_id = {row["id"]: row["text"] for row in api["report"]["results"]}
    assert by_id["knife_order"].startswith("right-to-left")
    assert "magnetic_board" in by_id["named_objects"]


def test_spec_paths_serve_the_api(client):
    cl, _ = client
    h = {"Authorization": "Bearer tok"}
    assert cl.post("/jobs", json={"task_ids": ["t1"], "model": "oracle"}).status_code == 401
    j = cl.post("/jobs", json={"task_ids": ["t1"], "model": "oracle", "n_attempts": 2}, headers=h)
    assert j.status_code == 201
    jid, rid = j.json()["id"], j.json()["runs"][0]["id"]
    assert cl.get(f"/jobs/{jid}", headers=h).json()["id"] == jid
    assert cl.get(f"/runs/{rid}", headers=h).json()["id"] == rid
    assert cl.get(f"/runs/{rid}/transcript", headers=h).status_code == 404  # exists as a route; no transcript yet
    assert cl.post(f"/jobs/{jid}/cancel", headers=h).json()["status"] == "cancelled"
    rr = cl.post(f"/runs/{rid}/retry", headers=h)
    assert rr.status_code == 201 and rr.json()["retry_of"] == rid and rr.json()["try_no"] == 2
    assert cl.post(f"/runs/{rid}/retry", headers=h).status_code == 409  # no longer the latest try
    # browsers without a session still get the login redirect, not JSON
    r = cl.get(f"/jobs/{jid}", headers={"accept": "text/html"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")


def test_artifacts_downloadable_with_bearer_token(client, env):
    cl, _ = client
    c, jid = make_job(env)
    rid = runs(c, jid)[0]["id"]
    trial = env.config.RUNS_DIR / rid / "t"
    trial.mkdir(parents=True)
    (trial / "ok.txt").write_text("fine")
    c.execute("UPDATE runs SET trial_dir=? WHERE id=?", (str(trial), rid))
    assert cl.get(f"/runs/{rid}/files/ok.txt", headers={"Authorization": "Bearer tok"}).text == "fine"
    assert cl.get(f"/runs/{rid}/files/ok.txt", headers={"Authorization": "Bearer bad"}, follow_redirects=False).status_code == 303



def test_sandboxes_page_joins_daytona_to_runs(client, env, monkeypatch):
    cl, config = client
    from app import sandbox, web
    c, jid = make_job(env, n_attempts=2)
    r1 = env.db.claim_next(c, "w")
    r2 = env.db.claim_next(c, "w")
    async def fake_list():
        return [{"id": "sb-1", "state": "STARTED", "run_id": r1["id"], "created_at": "", "cpu": 2, "memory_gb": 4, "snapshot": None},
                {"id": "sb-x", "state": "STARTED", "run_id": "not-ours", "created_at": "", "cpu": 2, "memory_gb": 4, "snapshot": None}]
    monkeypatch.setattr(sandbox, "list_detailed", fake_list)
    v = cl.get("/api/sandboxes", headers={"Authorization": "Bearer tok"}).json()
    by = {b["id"]: b for b in v["sandboxes"]}
    assert by["sb-1"]["run"]["id"] == r1["id"] and by["sb-x"]["run"] is None
    assert [r["id"] for r in v["running_runs_without_sandbox"]] == [r2["id"]]
    assert cl.get("/api/sandboxes").status_code == 401
    async def broken():
        raise RuntimeError("daytona down")
    monkeypatch.setattr(sandbox, "list_detailed", broken)
    assert "daytona down" in cl.get("/api/sandboxes", headers={"Authorization": "Bearer tok"}).json()["error"]






def test_tasks_registered_by_id_and_refreshed(env):
    c = env.db.connect()
    row = c.execute("SELECT * FROM tasks WHERE task_id='t1'").fetchone()
    assert row["instruction"] == "do it" and row["path"].endswith("/t1/v1") and row["latest_version"] == 1
    assert env.tasks.sync_from_source() == [("t1", 1, False)]   # idempotent re-registration
    (env.src / "instruction.md").write_text("do it differently")
    assert env.tasks.sync_from_source() == [("t1", 2, True)]    # content change -> new version
    row = c.execute("SELECT * FROM tasks WHERE task_id='t1'").fetchone()
    assert row["instruction"] == "do it differently" and row["path"].endswith("/t1/v2")
    assert c.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1


def test_migration_from_versioned_schema_keeps_jobs_and_runs(tmp_path, monkeypatch):
    """Real database from before versions were removed (platform/data/platform.db), migrated in a copy."""
    import importlib, shutil
    from pathlib import Path
    old = Path(__file__).resolve().parent.parent / "data" / "platform.db"
    if not old.exists():
        pytest.skip("no legacy database available")
    d = tmp_path / "data"
    d.mkdir()
    src = __import__("sqlite3").connect(old)
    dst = __import__("sqlite3").connect(d / "platform.db")
    src.backup(dst)
    src.close(); dst.close()
    before = __import__("sqlite3").connect(d / "platform.db")
    n_jobs, n_runs = before.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], before.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
    assert before.execute("SELECT 1 FROM sqlite_master WHERE name='task_versions'").fetchone()
    before.close()
    monkeypatch.setenv("DATA_DIR", str(d))
    from app import config, db
    importlib.reload(config); importlib.reload(db)
    db.init()
    db.init()  # idempotent
    c = db.connect()
    assert c.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == n_jobs
    assert c.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == n_runs
    assert not c.execute("SELECT 1 FROM sqlite_master WHERE name='task_versions'").fetchone()
    assert "task_version" in [r[1] for r in c.execute("PRAGMA table_info(runs)")]       # re-added as an int version
    assert c.execute("SELECT 1 FROM sqlite_master WHERE name='task_releases'").fetchone()
    assert {r[0] for r in c.execute("SELECT task_version FROM runs")} <= {1}
    assert "path" in [r[1] for r in c.execute("PRAGMA table_info(tasks)")]
    assert any(r["table"] == "tasks" and r["from"] == "task_id" for r in c.execute("PRAGMA foreign_key_list(runs)"))


@pytest.mark.asyncio
async def test_manual_retry_gets_a_fresh_automatic_budget(env, monkeypatch):
    monkeypatch.setenv("FAKE_HARBOR_MODE", "crash")
    monkeypatch.setattr(env.worker, "RETRY_BACKOFF_SEC", 0)
    c, jid = make_job(env)
    w = env.worker.Worker()
    async def drain():
        while (run := env.db.claim_next(w.conn, w.id)) is not None:
            await w.execute(run)
    await drain()
    assert [r["try_no"] for r in runs(c, jid)] == [1, 2, 3]       # original + 2 automatic retries
    env.db.manual_retry(c, runs(c, jid)[-1]["id"])                  # manual: never capped
    await drain()
    rs = runs(c, jid)
    assert [r["try_no"] for r in rs] == [1, 2, 3, 4, 5, 6]          # manual try 4 + its own 2 automatic retries
    assert [r["manual"] for r in rs] == [0, 0, 0, 1, 0, 0]


def test_runs_task_id_is_a_foreign_key(env):
    import sqlite3
    c, jid = make_job(env)
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("INSERT INTO runs(id, job_id, task_id, attempt, status, created_at) VALUES ('x', ?, 'no-such-task', 1, 'queued', 0)", (jid,))


def test_fk_migration_rebuilds_runs_and_keeps_rows(tmp_path, monkeypatch):
    """A database with the static-task schema but no FK on runs.task_id (production before this change)."""
    import importlib, sqlite3
    d = tmp_path / "data"
    d.mkdir()
    monkeypatch.setenv("DATA_DIR", str(d))
    from app import config, db
    importlib.reload(config); importlib.reload(db)
    old_schema = db.SCHEMA.replace("task_id          TEXT NOT NULL REFERENCES tasks(task_id),", "task_id          TEXT NOT NULL,")
    raw = sqlite3.connect(d / "platform.db")
    raw.executescript(old_schema)
    raw.execute("INSERT INTO tasks(task_id, environment, name, description, difficulty, instruction, task_toml, path, updated_at) "
                "VALUES ('t1','e','n','d','x','i','[task]','/p',0)")
    raw.execute("INSERT INTO jobs(id, created_by, agent, model, n_attempts, created_at) VALUES ('j1','me','oracle','oracle',2,0)")
    raw.execute("INSERT INTO runs(id, job_id, task_id, attempt, status, created_at) VALUES ('r1','j1','t1',1,'completed',0)")
    raw.execute("INSERT INTO runs(id, job_id, task_id, attempt, try_no, retry_of, status, manual, created_at) "
                "VALUES ('r2','j1','t1',1,2,'r1','queued',1,0)")
    raw.commit(); raw.close()
    db.init()
    db.init()  # idempotent
    c = db.connect()
    assert [tuple(r) for r in c.execute("SELECT id, retry_of, manual, status FROM runs ORDER BY id")] == \
        [("r1", None, 0, "completed"), ("r2", "r1", 1, "queued")]
    fks = {(r["from"], r["table"]) for r in c.execute("PRAGMA foreign_key_list(runs)")}
    assert fks == {("task_id", "tasks"), ("job_id", "jobs"), ("retry_of", "runs")}  # self-reference survives the rename
    assert {r[1] for r in c.execute("PRAGMA index_list(runs)")} >= {"runs_queue", "runs_job"}
    assert c.execute("PRAGMA foreign_key_check").fetchall() == []
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("INSERT INTO runs(id, job_id, task_id, attempt, status, created_at) VALUES ('r3','j1','nope',1,'queued',0)")


@pytest.mark.asyncio
async def test_agent_timeout_keeps_its_grade(env, monkeypatch):
    """Agent timeout: label it, keep the verifier's grade of what the agent left, don't retry."""
    monkeypatch.setenv("FAKE_HARBOR_MODE", "exc:AgentTimeoutError|Agent execution timed out after 900 seconds")
    monkeypatch.setenv("FAKE_TIMEOUT_REWARD", "0.4")
    c, jid = make_job(env)
    await execute_one(env, env.worker.Worker())
    r = runs(c, jid)
    assert len(r) == 1 and r[0]["failure_kind"] == "timeout" and r[0]["reward"] == 0.4


def test_summary_counts_agent_timeouts_as_graded(env):
    c, jid = make_job(env, n_attempts=4)
    outcomes = [("completed", None, 1.0), ("failed", "timeout", 0.5), ("failed", "timeout", None), ("failed", "infra", None)]
    for (status, kind, reward), r in zip(outcomes, runs(c, jid)):
        c.execute("UPDATE runs SET status=?, failure_kind=?, reward=? WHERE id=?", (status, kind, reward, r["id"]))
    s = env.db.job_summary(runs(c, jid), False)
    assert s["mean_reward"] == 0.5         # (1.0 + 0.5 + 0) / 3: infra failure has no grade
    assert s["pass_rate"] == 0.25          # 1 of 4 attempts reached reward 1
    assert s["counts"] == {"completed": 1, "failed:timeout": 2, "failed:infra": 1}


# ---------------- Task QA ----------------

def _finish_runs(env, c, jid, outcomes):
    """Give each run of the job a terminal state and a trial dir with typical files."""
    for (status, kind, reward), r in zip(outcomes, runs(c, jid)):
        trial = env.config.RUNS_DIR / r["id"] / f"t1__{r['id']}"
        (trial / "agent" / "sessions").mkdir(parents=True)
        (trial / "verifier").mkdir()
        (trial / "artifacts" / "deliverables").mkdir(parents=True)
        (trial / "agent" / "trajectory.json").write_text('{"steps": []}')
        (trial / "agent" / "sessions" / "secret.json").write_text("session data")
        (trial / "verifier" / "report.json").write_text('{"reward": 0.5}')
        (trial / "agent" / "oracle.txt").write_text("165 Killed blender -b ... key=" + "sk-test-SECRET-123456")
        (trial / "artifacts" / "deliverables" / "output.png").write_bytes(b"\x89PNG fake")
        (trial / "artifacts" / "deliverables" / "scene.blend").write_bytes(b"blend")
        (trial / "result.json").write_text('{"exception_info": null, "config": {"secret": "x"}, "agent_result": {"cost_usd": 0.1}}')
        c.execute("UPDATE runs SET status=?, failure_kind=?, reward=?, trial_dir=?, started_at=1, finished_at=2 WHERE id=?",
                  (status, kind, reward, str(trial), r["id"]))


def test_qa_eligibility_and_bundle(env, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-SECRET-123456")
    from app import qa
    c, jid = make_job(env, n_attempts=2)
    assert qa.eligible_tasks(c, jid) == []                      # runs still queued
    _finish_runs(env, c, jid, [("completed", None, 0.5), ("failed", "task", None)])
    assert qa.eligible_tasks(c, jid) == ["t1"]                  # failed runs count as finished
    job = dict(c.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone())
    root = qa.build_bundle(c, "qa1", [job], "t1", "check the lighting")
    traces = root / "environment" / "traces"
    run_dirs = sorted(p.name for p in (traces / "t1" / "runs").iterdir())
    assert run_dirs == sorted(r["id"] for r in runs(c, jid))    # every rollout, including the failed one
    rd = traces / "t1" / "runs" / run_dirs[0]
    assert (rd / "run.json").exists() and (rd / "agent" / "trajectory.json").exists()
    assert (rd / "deliverables" / "output.png").exists() and not (rd / "deliverables" / "scene.blend").exists()
    assert not (rd / "agent" / "sessions").exists()             # agent session files never copied
    assert "sk-test-SECRET" not in (rd / "agent" / "oracle.txt").read_text()   # secrets redacted
    assert "config" not in __import__("json").loads((rd / "result.json").read_text())  # trimmed to safe fields
    assert (traces / "t1" / "task" / "instruction.md").read_text() == "do it"
    instr = (root / "instruction.md").read_text()
    assert "check_design" in instr and "check the lighting" in instr
    assert (root / "environment" / "Dockerfile").exists() and (root / "tests" / "test.sh").exists()


def test_create_qa_validation_and_records(env):
    from app import qa
    c, jid = make_job(env, n_attempts=1)
    with pytest.raises(ValueError):
        qa.create_qa(c, job_ids=[jid], task_ids=["t1"], context="", model="m", created_by="me")   # not finished
    _finish_runs(env, c, jid, [("completed", None, 1.0)])
    with pytest.raises(LookupError):
        qa.create_qa(c, job_ids=["nope"], task_ids=["t1"], context="", model="m", created_by="me")
    with pytest.raises(ValueError):
        qa.create_qa(c, job_ids=[jid], task_ids=[], context="", model="m", created_by="me")
    qid = qa.create_qa(c, job_ids=[jid], task_ids=["t1"], context="", model="m", created_by="me")
    rep = c.execute("SELECT * FROM qa_reports WHERE id=?", (qid,)).fetchone()
    qa_job = c.execute("SELECT * FROM jobs WHERE id=?", (rep["qa_job_id"],)).fetchone()
    assert qa_job["kind"] == "qa" and qa_job["n_attempts"] == 1
    assert c.execute("SELECT environment FROM tasks WHERE task_id=?", (f"qa-{qid}-t1",)).fetchone()[0] == "qa"
    assert [r["task_id"] for r in runs(c, rep["qa_job_id"])] == [f"qa-{qid}-t1"]
    with pytest.raises(ValueError):                                     # can't QA a QA job
        qa.create_qa(c, job_ids=[rep["qa_job_id"]], task_ids=[f"qa-{qid}-t1"], context="", model="m", created_by="me")
    assert qa.report_view(c, qid)["status"] == "queued"


def test_worker_builds_qa_tasks_without_snapshot(env, monkeypatch):
    monkeypatch.setattr(env.config, "HARBOR_ENV_TYPE", "daytona")
    w = env.worker.Worker()
    cfg = w._harbor_config({"id": "r", "task_id": "qa-x", "claim_token": "t" * 32}, {"agent": "claude-code", "model": "m"},
                           "/p", "qa")
    assert cfg["environment"]["kwargs"]["auto_snapshot"] is False
    cfg = w._harbor_config({"id": "r", "task_id": "t1", "claim_token": "t" * 32}, {"agent": "claude-code", "model": "m"},
                           "/p", "blender")
    assert cfg["environment"]["kwargs"]["auto_snapshot"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("flags_json,status,n_flags,error", [
    ('[{"task_id":"t1","severity":"high","category":"resources","issue":"OOM","evidence":[{"run_id":null,"file":"x","excerpt":"Killed"}],"recommendation":"raise memory_mb"}]', "completed", 1, None),
    ("[]", "completed", 0, None),
    ("not json", "failed", 0, "invalid output"),
    ('[{"task_id":"t1","severity":"urgent","category":"resources","issue":"x","evidence":[],"recommendation":"y"}]', "failed", 0, "invalid output"),
])
async def test_qa_end_to_end_through_worker(env, monkeypatch, flags_json, status, n_flags, error):
    from app import qa
    monkeypatch.setenv("FAKE_FLAGS_JSON", flags_json)
    c, jid = make_job(env)
    _finish_runs(env, c, jid, [("failed", "task", None)])
    qid = qa.create_qa(c, job_ids=[jid], task_ids=["t1"], context="", model="m", created_by="me")
    w = env.worker.Worker()
    run = env.db.claim_next(w.conn, w.id)
    assert run["task_id"] == f"qa-{qid}-t1"       # the QA run goes through the ordinary queue
    await w.execute(run)
    v = qa.report_view(c, qid)
    assert v["status"] == status and len(v["flags"]) == n_flags
    assert (error is None and v["error"] is None) or error in v["error"]
    if n_flags:
        assert qa.task_summary(c)["t1"][0]["flags"][0]["recommendation"] == "raise memory_mb"


def test_qa_routes(client, env):
    cl, _ = client
    h = {"Authorization": "Bearer tok"}
    c, jid = make_job(env)
    _finish_runs(env, c, jid, [("completed", None, 1.0)])
    from app import config
    model = config.MODELS[0]
    assert cl.post(f"/jobs/{jid}/qa", json={"task_ids": ["t1"], "model": "gpt-9"}, headers=h).status_code == 400
    assert cl.post(f"/jobs/{jid}/qa", json={"task_ids": ["nope"], "model": model}, headers=h).status_code == 400
    assert cl.post(f"/jobs/nope/qa", json={"task_ids": ["t1"], "model": model}, headers=h).status_code == 404
    assert cl.post(f"/jobs/{jid}/qa", json={"task_ids": ["t1"], "model": model}).status_code == 401
    r = cl.post(f"/jobs/{jid}/qa", json={"task_ids": ["t1"], "model": model, "context": "focus"}, headers=h)
    assert r.status_code == 201 and r.json()["status"] == "queued" and r.json()["context"] == "focus"
    qid = r.json()["id"]
    assert cl.get(f"/qa/{qid}", headers=h).json()["id"] == qid
    assert list(cl.get("/qa", headers=h).json()) == ["t1"]
    assert all(not t["task_id"].startswith("qa-") for t in cl.get("/api/tasks", headers=h).json())   # QA tasks hidden
    assert cl.post("/jobs", json={"task_ids": [f"qa-{qid}-t1"], "model": "oracle"}, headers=h).status_code == 400


def test_multi_job_qa_labels_runs_and_lists_on_each_job(client, env):
    from app import qa, config
    cl, _ = client
    h = {"Authorization": "Bearer tok"}
    c = env.db.connect()
    oracle_job = env.db.create_job(c, created_by="me", agent="oracle", model="oracle", task_ids=["t1"], n_attempts=1)
    model_job = env.db.create_job(c, created_by="me", agent="claude-code", model=config.MODELS[0], task_ids=["t1"], n_attempts=2)
    _finish_runs(env, c, oracle_job, [("completed", None, 1.0)])
    assert qa.eligible_tasks(c, [oracle_job, model_job]) == []       # model job still running -> not QA-able
    _finish_runs(env, c, model_job, [("completed", None, 0.4), ("failed", "timeout", 0.0)])
    assert qa.eligible_tasks(c, [oracle_job, model_job]) == ["t1"]
    r = cl.post("/qa", json={"job_ids": [oracle_job, model_job], "task_ids": ["t1"], "model": config.MODELS[0]}, headers=h)
    assert r.status_code == 201 and r.json()["job_ids"] == [oracle_job, model_job]
    qid = r.json()["id"]
    import json as _j
    man = _j.loads((env.config.DATA_DIR / "qa" / qid / "t1" / "environment" / "traces" / "manifest.json").read_text())
    assert {(x["agent"], x["model"]) for x in man["tasks"]["t1"]} == {("oracle", "oracle"), ("claude-code", config.MODELS[0])}
    assert len(man["tasks"]["t1"]) == 3 and {j["job_id"] for j in man["jobs"]} == {oracle_job, model_job}
    instr = (env.config.DATA_DIR / "qa" / qid / "t1" / "instruction.md").read_text()
    assert "reference_solution" in instr and "grading_accuracy" in instr and "worker lost" in instr
    assert "lowest-reward and the highest-reward" in instr and ">= 0.5" in instr
    assert "programmatic or visual" in instr and "at or above the oracle" in instr
    assert [v["id"] for v in qa.reports_for_job(c, oracle_job)] == [qid] == [v["id"] for v in qa.reports_for_job(c, model_job)]
    assert cl.post("/qa", json={"job_ids": [], "task_ids": ["t1"], "model": config.MODELS[0]}, headers=h).status_code == 400


def test_qa_new_page_and_empty_media_note(client, env):
    from app import config
    cl, cfg = client
    c = env.db.connect()
    j1 = env.db.create_job(c, created_by="me", agent="oracle", model="oracle", task_ids=["t1"], n_attempts=1)
    _finish_runs(env, c, j1, [("completed", None, 1.0)])
    cfg.DEV_LOGIN = True
    cl.post("/auth/dev", data={"email": "a@ambitus.ai"})
    page = cl.get(f"/qa/new?job_ids={j1}").text
    assert "New Task QA" in page and 'name="task_ids" value="t1"' in page and "reference solution" in page
    jobs_page = cl.get("/jobs").text
    assert "QA selected jobs" in jobs_page and f'value="{j1}"' in jobs_page
    r = cl.post("/qa", data={"job_ids": [j1], "task_ids": ["t1"], "model": config.MODELS[0]}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/qa/")
    run = runs(c, j1)[0]
    from pathlib import Path
    (Path(run["trial_dir"]) / "artifacts" / "deliverables" / "output.mp4").write_bytes(b"x" * 48)
    assert "Empty file (48 bytes)" in cl.get(f"/runs/{run['id']}").text


def test_qa_reports_job_ids_migration(tmp_path, monkeypatch):
    import importlib, sqlite3
    d = tmp_path / "data"; d.mkdir()
    monkeypatch.setenv("DATA_DIR", str(d))
    from app import config, db
    importlib.reload(config); importlib.reload(db)
    raw = sqlite3.connect(d / "platform.db")
    raw.executescript(db.SCHEMA.replace("    job_ids     TEXT,                                    -- JSON list of the jobs whose rollouts are QA'd\n", ""))
    raw.execute("INSERT INTO jobs(id, created_by, agent, model, n_attempts, created_at) VALUES ('j1','me','a','m',1,0)")
    raw.execute("INSERT INTO jobs(id, created_by, agent, model, n_attempts, created_at, kind) VALUES ('q1','me','a','m',1,0,'qa')")
    raw.execute("INSERT INTO qa_reports(id, job_id, task_ids, context, model, qa_job_id, created_by, created_at) VALUES ('r1','j1','[]','','m','q1','me',0)")
    raw.commit(); raw.close()
    db.init()
    assert db.connect().execute("SELECT job_ids FROM qa_reports").fetchone()[0] == '["j1"]'


@pytest.mark.asyncio
async def test_qa_runs_once_per_task(env, monkeypatch):
    """Each task gets its own QA run with only its own rollouts; the report aggregates them."""
    import json as _j, shutil
    from app import qa
    t2 = env.src.parent / "t2"
    shutil.copytree(env.src, t2)
    (t2 / "instruction.md").write_text("do the other thing")
    env.tasks.sync_from_source()
    c = env.db.connect()
    jid = env.db.create_job(c, created_by="me", agent="oracle", model="oracle", task_ids=["t1", "t2"], n_attempts=1)
    _finish_runs(env, c, jid, [("completed", None, 1.0), ("completed", None, 0.5)])
    qid = qa.create_qa(c, job_ids=[jid], task_ids=["t1", "t2"], context="", model="m", created_by="me")
    per = c.execute("SELECT task_id, qa_job_id FROM qa_task_runs WHERE qa_id=? ORDER BY task_id", (qid,)).fetchall()
    assert [r["task_id"] for r in per] == ["t1", "t2"] and per[0]["qa_job_id"] != per[1]["qa_job_id"]
    for t in ("t1", "t2"):   # each bundle contains only its own task
        traces = env.config.DATA_DIR / "qa" / qid / t / "environment" / "traces"
        assert sorted(p.name for p in traces.iterdir() if p.is_dir()) == [t]
        assert list(_j.loads((traces / "manifest.json").read_text())["tasks"]) == [t]
    assert qa.report_view(c, qid)["status"] == "queued"
    w = env.worker.Worker()
    # t1's QA agent writes a flag (mislabelled with another task id: it must be attributed to t1); t2's agent fails
    monkeypatch.setenv("FAKE_FLAGS_JSON", '[{"task_id":"wrong","severity":"high","category":"resources","issue":"x","evidence":[{"run_id":null,"file":"f","excerpt":"e"}],"recommendation":"y"}]')
    r1 = env.db.claim_next(w.conn, w.id); await w.execute(r1)
    monkeypatch.setenv("FAKE_FLAGS_JSON", "not json")
    r2 = env.db.claim_next(w.conn, w.id); await w.execute(r2)
    v = qa.report_view(c, qid)
    by = {t["task_id"]: t for t in v["tasks"]}
    assert by["t1"]["status"] == "completed" and by["t1"]["flags"][0]["task_id"] == "t1"
    assert by["t2"]["status"] == "failed" and "invalid output" in by["t2"]["error"]
    assert v["status"] == "partial" and len(v["flags"]) == 1
    assert [e["status"] for e in qa.task_summary(c)["t2"]] == ["failed"]


def test_legacy_single_run_reports_migrate_to_per_task(tmp_path, monkeypatch):
    import importlib, sqlite3
    d = tmp_path / "data"; d.mkdir()
    monkeypatch.setenv("DATA_DIR", str(d))
    from app import config, db
    importlib.reload(config); importlib.reload(db)
    raw = sqlite3.connect(d / "platform.db")
    raw.executescript(db.SCHEMA)
    raw.execute("INSERT INTO jobs(id, created_by, agent, model, n_attempts, created_at) VALUES ('j1','me','a','m',1,0)")
    raw.execute("INSERT INTO jobs(id, created_by, agent, model, n_attempts, created_at, kind) VALUES ('q1','me','a','m',1,0,'qa')")
    raw.execute("INSERT INTO qa_reports(id, job_id, job_ids, task_ids, context, model, qa_job_id, created_by, created_at) "
                "VALUES ('r1','j1','[\"j1\"]','[\"a\",\"b\"]','','m','q1','me',0)")
    raw.commit(); raw.close()
    db.init(); db.init()
    rows = db.connect().execute("SELECT task_id, qa_job_id FROM qa_task_runs WHERE qa_id='r1' ORDER BY task_id").fetchall()
    assert [tuple(r) for r in rows] == [("a", "q1"), ("b", "q1")]


def test_qa_report_and_qa_pages_render(client, env):
    """Renders the QA HTML pages (report with two tasks, /qa, job page) so template errors are caught."""
    import json as _j, shutil
    from app import qa, config
    cl, cfg = client
    t2 = env.src.parent / "t2"
    shutil.copytree(env.src, t2)
    env.tasks.sync_from_source()
    c = env.db.connect()
    jid = env.db.create_job(c, created_by="me", agent="oracle", model="oracle", task_ids=["t1", "t2"], n_attempts=1)
    _finish_runs(env, c, jid, [("completed", None, 1.0), ("completed", None, 1.0)])
    qid = qa.create_qa(c, job_ids=[jid], task_ids=["t1", "t2"], context="focus here", model="m", created_by="me")
    cfg.DEV_LOGIN = True
    cl.post("/auth/dev", data={"email": "a@ambitus.ai"})
    assert "refresh" in cl.get(f"/qa/{qid}").text                     # queued: auto-refresh
    for r in c.execute("SELECT task_id, qa_job_id FROM qa_task_runs WHERE qa_id=?", (qid,)).fetchall():
        run = c.execute("SELECT * FROM runs WHERE job_id=?", (r["qa_job_id"],)).fetchone()
        d = config.RUNS_DIR / run["id"] / "t" / "artifacts" / "deliverables"; d.mkdir(parents=True)
        flags = [] if r["task_id"] == "t1" else [{"task_id": "t2", "severity": "high", "category": "grading_method",
                 "issue": "knife order judged visually", "evidence": [{"run_id": None, "file": "task/tests/rubric.json",
                 "excerpt": "knife_order"}], "recommendation": "check X order in code"}]
        (d / "flags.json").write_text(_j.dumps(flags))
        c.execute("UPDATE runs SET status='completed', trial_dir=? WHERE id=?", (str(d.parent.parent), run["id"]))
    page = cl.get(f"/qa/{qid}").text
    assert "2 tasks, one QA run each" in page and page.count("QA agent's transcript") == 2
    assert "knife order judged visually" in page and "No issues flagged." in page and "focus here" in page
    qa_page = cl.get("/qa").text
    assert "knife order judged visually" in qa_page
    assert qa_page.index(">Reports<") < qa_page.index(">Tasks<") < qa_page.index(">t1<")
    assert 'class="task-qa"' in qa_page and 'class="task-qa" open' not in qa_page
    assert '<details class="qa-more">' not in qa_page
    assert "(1 high)" in cl.get(f"/jobs/{jid}").text


def test_qa_index_truncates_after_five_reports():
    """The report list shows five rows; the rest stay behind one expander. Task sections start closed."""
    from app.web import templates
    reports = [{
        "id": f"r{i}", "status": "completed", "task_ids": ["t1"], "job_ids": ["j1"],
        "flags": [{"severity": "high"}] if i == 0 else [], "created_at": 1_700_000_000 - i,
    } for i in range(6)]
    html = templates.get_template("qa.html").render(user=None, reports=reports, by_task={
        "t1": [{"report_id": "r0", "job_ids": ["j1"], "created_at": 1, "status": "completed", "error": None,
                "flags": [{"severity": "high", "category": "check_design", "issue": "knife order",
                           "recommendation": "check it", "evidence": [{"run_id": None, "file": "rubric.json",
                                                                        "excerpt": "order"}]}]}],
    })
    assert html.index(">r0<") < html.index('class="qa-more"') < html.index(">r5<")
    assert "Show 1 older report" in html and ">r4<" in html.split('class="qa-more"')[0]
    assert 'class="task-qa" open' not in html
    assert "1 flag (1 high)" in html
    assert "knife order" in html


def test_bundle_extracts_trajectory_screenshots(env):
    """Images in the transcript (base64) become viewable files; the copied transcript stays small."""
    import base64, json as _j
    from app import qa
    c, jid = make_job(env)
    _finish_runs(env, c, jid, [("completed", None, 1.0)])
    run = runs(c, jid)[0]
    png = b"\x89PNG\r\n\x1a\n" + b"x" * 5000
    b64 = base64.b64encode(png).decode()
    # Claude Code's real shape: source has "type" twice ("base64" then the media type)
    block_text = ('{"type": "image", "source": {"type": "base64", "data": "' + b64 + '", "media_type": "image/png"}}'
                  '\n\n[metadata] {"type": "image", "file": {"base64": "' + b64 + '", "type": "image/png"}}')  # real shape
    traj = {"steps": [{"step_id": 3, "source": "agent", "tool_calls": [{"function_name": "Read", "arguments": {"file_path": "/app/output.png"}}],
                       "observation": {"results": [{"content": block_text, "extra": {"dup": b64}}]}}]}
    from pathlib import Path
    (Path(run["trial_dir"]) / "agent" / "trajectory.json").write_text(_j.dumps(traj))
    (Path(run["trial_dir"]) / "agent" / "claude-code.txt").write_text('{"data":"' + b64 + '"}\n{\\"data\\":\\"' + b64 + '\\"}')
    job = dict(c.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone())
    root = qa.build_bundle(c, "qa9", [job], "t1", "")
    rd = root / "environment" / "traces" / "t1" / "runs" / run["id"]
    assert (rd / "agent" / "screenshots" / "step-3-1.png").read_bytes() == png
    copied = (rd / "agent" / "trajectory.json").read_text()
    assert "[image: agent/screenshots/step-3-1.png]" in copied and b64 not in copied and len(copied) < 2000
    assert b64 not in (rd / "agent" / "claude-code.txt").read_text()


def test_trajectory_pointers_and_required_images(env):
    """The cleaned transcript points to screenshots in place; manifest lists every image the QA agent must view first."""
    import base64, json as _j
    from pathlib import Path
    from app import qa
    c, jid = make_job(env, n_attempts=2)
    _finish_runs(env, c, jid, [("completed", None, 1.0), ("completed", None, 0.8)])
    png = b"\x89PNG\r\n\x1a\n" + b"y" * 300
    b64 = base64.b64encode(png).decode()
    img = '{"type": "image", "source": {"type": "base64", "data": "' + b64 + '", "media_type": "image/png"}}'
    traj = {"steps": [
        {"step_id": 1, "source": "user", "message": "Render a red cube"},
        {"step_id": 2, "source": "agent", "message": "", "tool_calls": [{"function_name": "Bash", "arguments": {"command": "blender -b --python s.py"}}],
         "observation": {"results": [{"content": "Saved output.png"}]}},
        {"step_id": 3, "source": "agent", "message": "", "tool_calls": [{"function_name": "Read", "arguments": {"file_path": "/app/output.png"}}],
         "observation": {"results": [{"content": img}]}},
        {"step_id": 4, "source": "agent", "message": "The cube is too dark, adding a light."}]}
    for r in runs(c, jid):
        (Path(r["trial_dir"]) / "agent" / "trajectory.json").write_text(_j.dumps(traj))
    job = dict(c.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone())
    root = qa.build_bundle(c, "qa7", [job], "t1", "")
    traces = root / "environment" / "traces"
    rid = runs(c, jid)[0]["id"]
    traj = (traces / "t1" / "runs" / rid / "agent" / "trajectory.json").read_text()
    assert "[image: agent/screenshots/step-3-1.png]" in traj and "The cube is too dark, adding a light." in traj
    assert not (traces / "t1" / "runs" / rid / "agent" / "storyboard.md").exists()
    man = _j.loads((traces / "manifest.json").read_text())
    assert len(man["required_images"]) == 4 and "all 2 screenshots and 2 final renders" == man["images_note"]
    assert all((traces / p).exists() for p in man["required_images"])          # paths are relative to /qa
    assert "Step 0, before any analysis" in (root / "instruction.md").read_text()


def test_required_images_cap(env, monkeypatch):
    from pathlib import Path
    from app import qa
    monkeypatch.setattr(qa, "MAX_REQUIRED_IMAGES", 3)
    d = Path(env.config.DATA_DIR) / "capt" / "t1"
    for run in ("a", "b"):
        (d / "runs" / run / "agent" / "screenshots").mkdir(parents=True)
        (d / "runs" / run / "deliverables").mkdir(parents=True)
        for k in (1, 2, 10):
            (d / "runs" / run / "agent" / "screenshots" / f"step-{k}-1.png").write_bytes(b"x")
        (d / "runs" / run / "deliverables" / "output.png").write_bytes(b"x")
    req, note = qa._required_images(d)
    assert "exceed 3" in note
    assert sorted(req) == sorted(["t1/runs/a/agent/screenshots/step-10-1.png", "t1/runs/b/agent/screenshots/step-10-1.png",
                                  "t1/runs/a/deliverables/output.png", "t1/runs/b/deliverables/output.png"])  # natural order: 10 is last


def test_run_page_shows_screenshot_inline(client, env):
    import base64, json as _j
    from pathlib import Path
    cl, cfg = client
    c, jid = make_job(env)
    _finish_runs(env, c, jid, [("completed", None, 1.0)])
    r = runs(c, jid)[0]
    b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"z" * 400).decode()
    img = '{"type": "image", "source": {"type": "base64", "data": "' + b64 + '", "media_type": "image/png"}}\n\n[metadata] {"file": {"base64": "' + b64 + '"}}'
    (Path(r["trial_dir"]) / "agent" / "trajectory.json").write_text(_j.dumps({"steps": [
        {"step_id": 1, "source": "agent", "tool_calls": [{"function_name": "Read", "arguments": {"file_path": "/app/output.png"}}],
         "observation": {"results": [{"content": img}]}}]}))
    cfg.DEV_LOGIN = True
    cl.post("/auth/dev", data={"email": "a@ambitus.ai"})
    page = cl.get(f"/runs/{r['id']}").text
    assert f'src="data:image/png;base64,{b64}"' in page and "screenshot the agent looked at" in page
    assert page.count(b64) == 1                                    # shown once as an image, not dumped as text
    api = cl.get(f"/runs/{r['id']}/transcript", headers={"Authorization": "Bearer tok"}).json()
    assert "display" not in api["steps"][0]["observation"]["results"][0]   # API returns the raw trajectory


# ---------------- dashboard + live streaming ----------------

def test_usage_recorded_and_dashboard(client, env):
    import json as _j
    from pathlib import Path
    cl, cfg = client
    c, jid = make_job(env, n_attempts=2)
    _finish_runs(env, c, jid, [("completed", None, 1.0), ("failed", "infra", None)])
    for r, cost in zip(runs(c, jid), (0.25, 0.05)):
        (Path(r["trial_dir"]) / "result.json").write_text(_j.dumps({"agent_result": {"cost_usd": cost, "n_input_tokens": 1000, "n_output_tokens": 50}}))
    assert env.db.backfill_usage(c) == 2
    assert env.db.backfill_usage(c) == 0                                   # idempotent
    assert [r["cost_usd"] for r in runs(c, jid)] == [0.25, 0.05]
    d = cl.get("/dashboard", headers={"Authorization": "Bearer tok"}).json()
    roll = next(x for x in d["totals"] if x["kind"] == "rollout")
    assert roll["runs"] == 2 and roll["total_cost_usd"] == 0.3 and roll["mean_reward"] == 1.0 and roll["input_tokens"] == 2000
    assert d["by_task"][0]["task_id"] == "t1" and d["by_model"][0]["model"] == "oracle"
    assert d["by_job"][0]["job_id"] == jid
    cfg.DEV_LOGIN = True
    cl.post("/auth/dev", data={"email": "a@ambitus.ai"})
    page = cl.get("/dashboard").text
    assert "Duration &amp; cost" in page and "$0.30" in page


def test_running_run_shows_live_transcript_and_log(client, env):
    import json as _j
    cl, cfg = client
    c, jid = make_job(env)
    run = env.db.claim_next(c, "w")                                        # running, trial_dir not recorded yet
    live = env.config.RUNS_DIR / run["id"] / f"t1__{run['id']}" / "agent"
    live.mkdir(parents=True)
    (live / "trajectory.json").write_text(_j.dumps({"steps": [{"step_id": 1, "source": "agent", "message": "building the scene now"}]}))
    (env.config.RUNS_DIR / run["id"] / "harbor.log").write_text("Starting trial: t1\nAgent: claude-code\n")
    cfg.DEV_LOGIN = True
    cl.post("/auth/dev", data={"email": "a@ambitus.ai"})
    page = cl.get(f"/runs/{run['id']}").text
    assert "Live" in page and "building the scene now" in page and "Agent: claude-code" in page and 'content="5"' in page
    tr = cl.get(f"/runs/{run['id']}/transcript", headers={"Authorization": "Bearer tok"}).json()
    assert tr["steps"][0]["message"] == "building the scene now"


def test_daytona_runs_stream(env, monkeypatch):
    monkeypatch.setattr(env.config, "HARBOR_ENV_TYPE", "daytona")
    cfg = env.worker.Worker()._harbor_config({"id": "r", "task_id": "t1", "claim_token": "t" * 32},
                                             {"agent": "claude-code", "model": "m"}, "/p", "blender")
    assert cfg["environment"]["stream"] is True


# ---------------- task versions ----------------

def test_versions_created_only_on_content_change(env):
    import os, time as _t
    c = env.db.connect()
    store = env.config.DATA_DIR / "tasks" / "t1"
    assert env.tasks.versions(c, "t1") == [1] and sorted(p.name for p in store.iterdir()) == ["v1"]
    assert env.tasks.sync_from_source() == [("t1", 1, False)]                  # unchanged: no new copy
    f = env.src / "instruction.md"
    st = f.stat(); os.utime(f, (st.st_atime, st.st_mtime + 100))               # touched, same content
    assert env.tasks.sync_from_source() == [("t1", 1, False)]
    assert sorted(p.name for p in store.iterdir()) == ["v1"]
    f.write_text("do it better")
    assert env.tasks.sync_from_source() == [("t1", 2, True)]
    assert env.tasks.versions(c, "t1") == [1, 2]
    assert (store / "v1" / "instruction.md").read_text() == "do it"            # v1 copy untouched
    assert (store / "v2" / "instruction.md").read_text() == "do it better"
    assert c.execute("SELECT latest_version FROM tasks WHERE task_id='t1'").fetchone()[0] == 2


def test_jobs_default_to_latest_and_can_pin_older(env):
    c = env.db.connect()
    (env.src / "instruction.md").write_text("v2 text")
    env.tasks.sync_from_source()
    j_latest = env.db.create_job(c, created_by="me", agent="oracle", model="oracle", task_ids=["t1"], n_attempts=2)
    assert {r["task_version"] for r in runs(c, j_latest)} == {2}
    j_old = env.db.create_job(c, created_by="me", agent="oracle", model="oracle", task_ids=["t1"], n_attempts=1,
                              task_versions={"t1": 1})
    assert [r["task_version"] for r in runs(c, j_old)] == [1]
    n_jobs = c.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    with pytest.raises(ValueError):
        env.db.create_job(c, created_by="me", agent="oracle", model="oracle", task_ids=["t1"], n_attempts=1,
                          task_versions={"t1": 9})
    assert c.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == n_jobs     # nothing created


def test_retries_keep_task_version(env):
    c = env.db.connect()
    (env.src / "instruction.md").write_text("v2 text")
    env.tasks.sync_from_source()
    jid = env.db.create_job(c, created_by="me", agent="oracle", model="oracle", task_ids=["t1"], n_attempts=1,
                            task_versions={"t1": 1})
    run = env.db.claim_next(c, "w")
    env.db.finish(c, run["id"], run["claim_token"], status="failed", failure_kind="infra")
    with env.db.tx(c):
        auto = env.db.enqueue_retry(c, run, delay_sec=0)
    assert c.execute("SELECT task_version FROM runs WHERE id=?", (auto,)).fetchone()[0] == 1
    r2 = env.db.claim_next(c, "w")
    env.db.finish(c, r2["id"], r2["claim_token"], status="completed", reward=1.0)
    manual = env.db.manual_retry(c, r2["id"])
    assert c.execute("SELECT task_version FROM runs WHERE id=?", (manual,)).fetchone()[0] == 1


@pytest.mark.asyncio
async def test_worker_runs_the_pinned_version(env):
    import json as _j
    c = env.db.connect()
    (env.src / "instruction.md").write_text("v2 text")
    env.tasks.sync_from_source()
    path1, toml1 = env.tasks.resolve(c, "t1", 1)
    assert path1.endswith("/t1/v1") and "[task]" in toml1
    assert env.tasks.resolve(c, "t1", 2)[0].endswith("/t1/v2")
    env.db.create_job(c, created_by="me", agent="oracle", model="oracle", task_ids=["t1"], n_attempts=1,
                      task_versions={"t1": 1})
    w = env.worker.Worker()
    run = env.db.claim_next(w.conn, w.id)
    await w.execute(run)
    cfg = _j.loads((env.config.RUNS_DIR / run["id"] / "harbor-config.json").read_text())
    assert cfg["task"]["path"] == path1


def test_web_task_versions(client, env):
    cl, cfg = client
    h = {"Authorization": "Bearer tok"}
    c = env.db.connect()
    (env.src / "instruction.md").write_text("v2 text")
    env.tasks.sync_from_source()
    j = cl.post("/jobs", json={"task_ids": ["t1"], "model": "oracle", "task_versions": {"t1": 1}}, headers=h)
    assert j.status_code == 201 and j.json()["runs"][0]["task_version"] == 1
    j2 = cl.post("/jobs", json={"task_ids": ["t1"], "model": "oracle"}, headers=h).json()
    assert j2["runs"][0]["task_version"] == 2
    assert cl.post("/jobs", json={"task_ids": ["t1"], "model": "oracle", "task_versions": {"t1": 7}}, headers=h).status_code == 400
    cfg.DEV_LOGIN = True
    cl.post("/auth/dev", data={"email": "a@ambitus.ai"})
    page = cl.get("/environments/blender").text
    assert 'name="version_t1"' in page                                         # t1 has 2 versions -> selector
    r = cl.post("/jobs/new", data={"task_ids": "t1", "model": "oracle", "n_attempts": 1, "version_t1": "1"},
                follow_redirects=False)
    assert r.status_code == 303
    new_job = r.headers["location"].rsplit("/", 1)[1]
    assert [x["task_version"] for x in runs(c, new_job)] == [1]


def test_environment_page_hides_selector_for_single_version(client, env):
    cl, cfg = client
    cfg.DEV_LOGIN = True
    cl.post("/auth/dev", data={"email": "a@ambitus.ai"})
    assert 'name="version_t1"' not in cl.get("/environments/blender").text


def test_dashboard_task_model_table(client, env):
    """One row per task x model; the task cell is merged across its models (rowspan)."""
    cl, cfg = client
    c = env.db.connect()
    for model, agent, cost in (("oracle", "oracle", 0.0), ("m-a", "claude-code", 0.2), ("m-b", "claude-code", 0.1)):
        jid = env.db.create_job(c, created_by="me", agent=agent, model=model, task_ids=["t1"], n_attempts=2)
        c.execute("UPDATE runs SET status='completed', reward=1.0, started_at=0, finished_at=90, cost_usd=? WHERE job_id=?", (cost, jid))
    rows = cl.get("/dashboard", headers={"Authorization": "Bearer tok"}).json()["by_task_model"]
    assert [(r["task_id"], r["model"], r["runs"], r["total_cost_usd"]) for r in rows] == \
        [("t1", "m-a", 2, 0.4), ("t1", "m-b", 2, 0.2), ("t1", "oracle", 2, 0.0)]
    cfg.DEV_LOGIN = True
    cl.post("/auth/dev", data={"email": "a@ambitus.ai"})
    page = cl.get("/dashboard").text
    section = page[page.index("By task × model"):page.index("By job")]
    assert section.count('rowspan="3"') == 1 and section.count(">t1<") == 1


def test_qa_has_six_categories_and_legacy_flags_still_display(env):
    """Six consolidated categories; flags from older reports (11-category era) are mapped, not rejected."""
    import json as _j
    from pathlib import Path
    from app import qa
    assert qa.CATEGORIES == ("environment", "reference_solution", "grading_accuracy", "rubric_coverage",
                             "check_design", "instruction_clarity")
    c, jid = make_job(env)
    _finish_runs(env, c, jid, [("completed", None, 1.0)])
    qid = qa.create_qa(c, job_ids=[jid], task_ids=["t1"], context="", model="m", created_by="me")
    instr = (env.config.DATA_DIR / "qa" / qid / "t1" / "instruction.md").read_text()
    for cat in qa.CATEGORIES:
        assert f"**{cat}**" in instr
    for old in ("resources", "grader_behavior", "spurious_criterion", "check_fidelity"):
        assert f"**{old}**" not in instr
    qa_job = c.execute("SELECT qa_job_id FROM qa_task_runs WHERE qa_id=?", (qid,)).fetchone()[0]
    run = runs(c, qa_job)[0]
    d = env.config.RUNS_DIR / run["id"] / "t" / "artifacts" / "deliverables"
    d.mkdir(parents=True)
    old_flags = [{"task_id": "t1", "severity": "high", "category": c_, "issue": c_, "evidence": [{"run_id": None, "file": "f", "excerpt": "e"}],
                  "recommendation": "r"} for c_ in ("resources", "reward_correctness", "coverage", "grading_method", "instruction_clarity")]
    (d / "flags.json").write_text(_j.dumps(old_flags))
    c.execute("UPDATE runs SET status='completed', trial_dir=? WHERE id=?", (str(d.parent.parent), run["id"]))
    v = qa.report_view(c, qid)
    assert v["status"] == "completed"
    assert {f["issue"]: f["category"] for f in v["flags"]} == {"resources": "environment", "reward_correctness": "grading_accuracy",
        "coverage": "rubric_coverage", "grading_method": "check_design", "instruction_clarity": "instruction_clarity"}
