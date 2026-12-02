"""The worker: `python -m app.worker`.

Loop: claim up to MAX_CONCURRENCY queued runs; for each, start `harbor trial start` as a subprocess (Harbor
creates the Daytona sandbox, runs the agent, runs the grader, downloads the results, deletes the sandbox).
While it runs we heartbeat the lease and watch for three things: a cancel request, the hard deadline, and
worker shutdown. When it ends we read Harbor's result.json and write the terminal state (fenced by claim token).

Failure handling:
  * Daytona hangs or failures stay inside one run: each run is its own OS process with its own deadline,
    and the claim loop never waits on any run.
  * Worker killed (SIGKILL / OOM / machine gone): its harbor children die too (PDEATHSIG on Linux), the
    leases stop being renewed, and the reaper (in any worker) finds the expired leases, deletes those
    sandboxes by label, records "worker lost", and enqueues a linked retry.
  * Graceful shutdown (deploy, SIGTERM): stop claiming, kill our harbor processes, delete their sandboxes,
    and requeue them right away as linked retries, without waiting for the leases to expire.
"""
import asyncio
import json
import logging
import os
import signal
import socket
import sys
import time
import uuid
from pathlib import Path

from . import config, db, sandbox, tasks

log = logging.getLogger("worker")

MAX_AUTO_RETRIES = int(os.environ.get("MAX_AUTO_RETRIES", "2"))
MAX_TOTAL_TRIES = int(os.environ.get("MAX_TOTAL_TRIES", "6"))  # automatic tries per chain, any cause (loop guard)
RETRY_BACKOFF_SEC = float(os.environ.get("RETRY_BACKOFF_SEC", "30"))
REAPER_INTERVAL_SEC = 15
MIN_FREE_MEMORY_MB = int(os.environ.get("MIN_FREE_MEMORY_MB", "700"))  # one harbor process is ~400 MB RSS
ORPHAN_SWEEP_INTERVAL_SEC = 120

# ---- failure classification (Harbor's exception_info.exception_type -> our kind) ----
# Timeout = the AGENT ran out of time. A result about the model: the verifier still grades what it left behind.
# Setup/start timeouts (sandbox creation, agent install) are infrastructure and fall through to retryable infra.
# (A sandbox that silently hangs mid-agent-phase also surfaces as AgentTimeoutError; telling those apart would need a
# liveness probe during the run, not built.)
TIMEOUT_ERRORS = {"AgentTimeoutError"}
TASK_ERRORS = {  # the task/environment itself is broken or under-provisioned; retrying won't help
    "SandboxBuildFailedError", "RewardFileNotFoundError", "RewardFileEmptyError", "AddTestsDirError",
    "MemoryLimitExceededError", "SandboxLikelyOutOfMemoryError", "ImageMirrorError",
    "VerifierTimeoutError",  # the grader is too slow for its own time limit
}
NON_RETRYABLE_INFRA = {  # config problems: infra, but retrying is pointless
    "ApiKeyRejectedError", "MissingModelCredentialError", "ModelNotFoundError", "AgentAuthenticationError",
    "MissingExtraError", "ApiUsageLimitError",
}


def classify(exc_type: str) -> tuple[str, bool]:
    """Return (failure_kind, retryable). Unknown exceptions are treated as infra and retried (capped)."""
    if exc_type in TIMEOUT_ERRORS:
        return "timeout", False
    if exc_type in TASK_ERRORS:
        return "task", False
    if exc_type in NON_RETRYABLE_INFRA:
        return "infra", False
    return "infra", True


def tail(path: Path, n: int = 6000) -> str:
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - n))
            return f.read().decode(errors="replace")
    except OSError:
        return ""


def _child_setup():
    """Runs in the harbor child before exec: own process group (so we can signal the whole tree),
    and on Linux, ask the kernel to SIGKILL the child if the worker dies, so no zombie harbor keeps working."""
    os.setsid()
    if sys.platform.startswith("linux"):
        import ctypes
        ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGKILL)  # PR_SET_PDEATHSIG


class Worker:
    def __init__(self):
        self.id = f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:6]}"
        self.conn = db.connect()
        self.active: dict[str, asyncio.Task] = {}
        self.shutting_down = asyncio.Event()

    # ---------------- main loops ----------------

    async def run_forever(self):
        log.info("worker %s starting (concurrency=%d, env=%s)", self.id, config.MAX_CONCURRENCY, config.HARBOR_ENV_TYPE)
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, self.shutting_down.set)
        reaper = asyncio.create_task(self.reaper_loop())
        while not self.shutting_down.is_set():
            # Admission control: one new run per loop tick (staggers harbor start-ups, which are CPU-heavy),
            # and only if there's enough free memory for another harbor process (~400 MB each).
            if len(self.active) < config.MAX_CONCURRENCY and self._memory_ok():
                run = db.claim_next(self.conn, self.id)
            else:
                run = None
            if run:
                log.info("claimed run %s (%s attempt %s try %s)", run["id"], run["task_id"], run["attempt"], run["try_no"])
                t = asyncio.create_task(self.execute(run))
                self.active[run["id"]] = t
                t.add_done_callback(lambda _t, rid=run["id"]: self.active.pop(rid, None))
            try:
                await asyncio.wait_for(self.shutting_down.wait(), timeout=2)
            except asyncio.TimeoutError:
                pass
        log.info("shutting down: releasing %d active runs", len(self.active))
        if self.active:
            await asyncio.gather(*self.active.values(), return_exceptions=True)
        reaper.cancel()

    async def reaper_loop(self):
        last_sweep = 0.0
        while True:
            try:
                for run in db.expired_runs(self.conn):
                    if run["id"] in self.active:
                        continue  # ours and alive (e.g. heartbeat delayed); never reap our own
                    await self.reap(run)
                if time.time() - last_sweep > ORPHAN_SWEEP_INTERVAL_SEC:
                    last_sweep = time.time()
                    await self.sweep_orphans()
            except Exception:  # noqa: BLE001
                log.exception("reaper iteration failed")
            await asyncio.sleep(REAPER_INTERVAL_SEC)

    async def reap(self, run):
        """A run whose owner stopped heartbeating: destroy its sandbox, record why, and retry if appropriate."""
        log.warning("reaping run %s (worker %s lease expired)", run["id"], run["worker_id"])
        await sandbox.delete_for_run(run["id"])
        trial_dir = self._trial_dir(run)
        with db.tx(self.conn):
            if run["cancel_requested"]:
                db.finish(self.conn, run["id"], run["claim_token"], status="cancelled",
                          error=f"cancelled (owning worker {run['worker_id']} was lost; sandbox destroyed by reaper)",
                          trial_dir=str(trial_dir) if trial_dir.exists() else None)
            elif db.finish(self.conn, run["id"], run["claim_token"], status="failed", failure_kind="infra",
                           error=f"worker lost: {run['worker_id']} stopped heartbeating (crash/kill/deploy)",
                           log_tail=tail(self._run_dir(run) / "harbor.log"),
                           trial_dir=str(trial_dir) if trial_dir.exists() else None):
                self._maybe_retry(run, retryable=True)

    async def sweep_orphans(self):
        """Delete any sandbox of ours whose run is no longer running (e.g. we crashed between Harbor exiting
        and cleanup). The TTL on each sandbox is the final backstop if even this fails."""
        try:
            ours = await sandbox.list_ours()
        except Exception as e:  # noqa: BLE001
            log.warning("orphan sweep: list failed: %r", e)
            return
        for sb_id, labels, state in ours:
            rid = labels.get("run_id")
            row = self.conn.execute("SELECT status FROM runs WHERE id=?", (rid,)).fetchone() if rid else None
            if row is None:
                # Not a run in OUR database (e.g. another deployment misconfigured with the same label).
                # Never delete what we can't account for; the Daytona TTL cleans it up eventually.
                log.warning("orphan sweep: skipping sandbox %s with unknown run %s", sb_id, rid)
            elif row["status"] != "running":
                log.warning("orphan sweep: deleting sandbox %s (run %s is %s)", sb_id, rid, row["status"])
                await sandbox.delete_for_run(rid)

    def _memory_ok(self) -> bool:
        """True if MemAvailable leaves room for one more harbor process. Always true where /proc is absent (macOS)."""
        try:
            for line in open("/proc/meminfo"):
                if line.startswith("MemAvailable:"):
                    ok = int(line.split()[1]) // 1024 >= MIN_FREE_MEMORY_MB
                    if not ok:
                        log.info("holding off claims: less than %d MB available", MIN_FREE_MEMORY_MB)
                    return ok
        except OSError:
            pass
        return True

    # ---------------- one run ----------------

    def _run_dir(self, run) -> Path:
        return config.RUNS_DIR / run["id"]

    def _trial_dir(self, run) -> Path:
        return self._run_dir(run) / f"{run['task_id']}__{run['id']}"

    def _harbor_config(self, run, job, task_path: str, environment: str = "") -> dict:
        agent = {"name": job["agent"]}
        if job["agent"] != "oracle":
            agent["model_name"] = job["model"]
        env = {"type": config.HARBOR_ENV_TYPE, "delete": True,
               # live streaming: Harbor re-downloads the agent's transcript over SSH every 2 s during the run,
               # so the run page can show progress before the run finishes
               "stream": config.HARBOR_ENV_TYPE == "daytona"}
        if config.HARBOR_ENV_TYPE == "daytona":
            env["kwargs"] = {
                # build each task image once, reuse after. QA tasks have unique contents (their evidence bundle),
                # so a snapshot would never be reused: build those straight from the Dockerfile.
                "auto_snapshot": environment != "qa",
                "ttl_minutes": config.SANDBOX_TTL_MINUTES,   # Daytona deletes it even if we all die
                "labels": sandbox.run_labels(run["id"], run["claim_token"]),
            }
        return {
            "task": {"path": task_path},
            "trial_name": f"{run['task_id']}__{run['id']}",
            "trials_dir": str(self._run_dir(run)),
            "agent": agent,
            "environment": env,
            # Harbor only downloads /logs by default; the deliverables (render, video, .blend) live in /app and
            # would vanish with the sandbox. Keep them (minus the large input assets) so the UI and QA can see
            # exactly what was graded.
            "artifacts": [{"source": "/app", "destination": "deliverables", "exclude": ["starting_assets"]}],
        }

    async def execute(self, run):
        rid, token = run["id"], run["claim_token"]
        run_dir = self._run_dir(run)
        run_dir.mkdir(parents=True, exist_ok=True)
        job = self.conn.execute("SELECT * FROM jobs WHERE id=?", (run["job_id"],)).fetchone()
        task = self.conn.execute("SELECT * FROM tasks WHERE task_id=?", (run["task_id"],)).fetchone()
        task_path, task_toml = tasks.resolve(self.conn, run["task_id"], run["task_version"])  # the run's pinned version
        to = tasks.task_timeouts(task_toml)
        deadline = time.time() + to["build"] + to["agent"] + to["verifier"] + config.RUN_DEADLINE_SLACK_SEC

        cfg_path = run_dir / "harbor-config.json"
        cfg_path.write_text(json.dumps(self._harbor_config(run, job, task_path, task["environment"]), indent=2))
        env = {**os.environ, "JUDGE_MODEL": config.JUDGE_MODEL}
        logf = open(run_dir / "harbor.log", "ab")
        try:
            proc = await asyncio.create_subprocess_exec(
                "harbor", "trial", "start", "-c", str(cfg_path),
                cwd=run_dir, env=env, stdin=asyncio.subprocess.DEVNULL, stdout=logf, stderr=logf,
                preexec_fn=_child_setup)
        except Exception as e:  # noqa: BLE001 - couldn't even start harbor
            logf.close()
            self._finish_failed(run, "infra", f"failed to start harbor: {e!r}", retryable=True)
            return

        reason = None  # why we stopped it early: cancel | timeout | shutdown | lost
        last_hb = 0.0
        while True:
            try:
                await asyncio.wait_for(proc.wait(), timeout=2)
                break
            except asyncio.TimeoutError:
                pass
            # Checked every ~2s loop: shutdown, deadline, and cancel (a cheap read). The lease renewal (a write)
            # only happens every HEARTBEAT_SECONDS.
            if self.shutting_down.is_set():
                reason = "shutdown"
            elif time.time() > deadline:
                reason = "timeout"
            elif time.time() - last_hb >= config.HEARTBEAT_SECONDS:
                last_hb = time.time()
                if db.heartbeat(self.conn, rid, token) is None:
                    reason = "lost"
            if not reason:
                row = self.conn.execute("SELECT cancel_requested, claim_token FROM runs WHERE id=?", (rid,)).fetchone()
                if row["claim_token"] != token:
                    reason = "lost"
                elif row["cancel_requested"]:
                    reason = "cancel"
            if reason:
                log.info("stopping run %s: %s", rid, reason)
                await self._stop(proc)
                break
        logf.close()

        # Whatever Harbor didn't clean up, we do. Idempotent; Harbor has usually deleted it already.
        deleted = await sandbox.delete_for_run(rid)

        if reason == "lost":
            return  # someone else (the reaper) owns this run now; write nothing
        self._finalize(run, proc.returncode, reason, deleted)
        trial_dir = self._trial_dir(run)
        db.record_usage(self.conn, rid, trial_dir if trial_dir.exists() else None)  # tokens + cost for the dashboard

    async def _stop(self, proc):
        """SIGINT first (Harbor's own cleanup: download logs, delete sandbox), then SIGKILL if it dawdles."""
        for sig, grace in ((signal.SIGINT, 45), (signal.SIGKILL, 10)):
            try:
                os.killpg(proc.pid, sig)
            except ProcessLookupError:
                return
            try:
                await asyncio.wait_for(proc.wait(), timeout=grace)
                return
            except asyncio.TimeoutError:
                continue

    def _finalize(self, run, returncode, reason, deleted=()):
        rid, token = run["id"], run["claim_token"]
        trial_dir = self._trial_dir(run)
        result_path = trial_dir / "result.json"
        result = None
        if result_path.exists():
            try:
                result = json.loads(result_path.read_text())
            except json.JSONDecodeError:
                result = None
        harbor_tail = tail(self._run_dir(run) / "harbor.log")
        td = str(trial_dir) if trial_dir.exists() else None

        if reason == "cancel":
            # Say what actually happened to the sandbox, so the UI never claims a cleanup that didn't occur.
            if deleted:
                what = f"sandbox {', '.join(deleted)} destroyed by the platform"
            elif td is None:
                what = "Harbor was still starting; no sandbox had been created"
            else:
                what = "Harbor removed its sandbox during shutdown; none left to destroy"
            with db.tx(self.conn):
                db.finish(self.conn, rid, token, status="cancelled", error=f"cancelled while running; {what}",
                          log_tail=harbor_tail, trial_dir=td)
            return
        if reason == "shutdown":
            self._finish_failed(run, "infra", "worker shut down mid-run (deploy/restart); requeued",
                                retryable=True, log_tail=harbor_tail, trial_dir=td, delay=0, count_against_cap=False)
            return
        if reason == "timeout":
            # Harbor enforces every task.toml timeout itself, so reaching our (larger) deadline means Harbor or a
            # Daytona call hung: infrastructure, retried.
            self._finish_failed(run, "infra", "harbor hung past the platform deadline (task timeouts + slack); killed",
                                retryable=True, log_tail=harbor_tail, trial_dir=td)
            return

        if result is None:
            self._finish_failed(run, "infra", f"harbor exited {returncode} without writing result.json",
                                retryable=True, log_tail=harbor_tail, trial_dir=td)
            return

        reward = ((result.get("verifier_result") or {}).get("rewards") or {}).get("reward")
        exc = result.get("exception_info")
        if exc:
            kind, retryable = classify(exc.get("exception_type", ""))
            msg = f"{exc.get('exception_type')}: {(exc.get('exception_message') or '')[:800]}"
            if "code 137" in (exc.get("exception_message") or ""):
                # SIGKILL inside the sandbox: almost always the sandbox's memory limit. A property of the task's
                # resources (task.toml memory_mb), so retrying the same config can't help.
                kind, retryable = "task", False
                msg += " | killed by SIGKILL (exit 137): likely out of memory; check the task's memory_mb"
            log_tail = (exc.get("exception_traceback") or "")[-3000:] + "\n--- harbor.log ---\n" + harbor_tail[-3000:]
            self._finish_failed(run, kind, msg, retryable=retryable, log_tail=log_tail, trial_dir=td, reward=reward)
            return
        if reward is None:
            self._finish_failed(run, "task", "grader produced no reward", retryable=False,
                                log_tail=tail(trial_dir / "verifier" / "test-stdout.txt") or harbor_tail, trial_dir=td)
            return
        with db.tx(self.conn):
            db.finish(self.conn, rid, token, status="completed", reward=float(reward), trial_dir=td)
        log.info("run %s completed reward=%s", rid, reward)

    def _finish_failed(self, run, kind, error, *, retryable, log_tail=None, trial_dir=None, reward=None, delay=None,
                       count_against_cap=True):
        with db.tx(self.conn):
            if db.finish(self.conn, run["id"], run["claim_token"], status="failed", failure_kind=kind, error=error,
                         log_tail=log_tail, trial_dir=trial_dir, reward=reward):
                self._maybe_retry(run, retryable=retryable and kind == "infra", delay=delay,
                                  count_against_cap=count_against_cap)
        log.warning("run %s failed (%s): %s", run["id"], kind, error[:200])

    def _chain_start(self, run) -> int:
        """try_no where this run's retry chain began: the original (1) or the latest manual retry at or before it."""
        row = self.conn.execute(
            "SELECT MAX(try_no) FROM runs WHERE job_id=? AND task_id=? AND attempt=? AND try_no<=? AND manual=1",
            (run["job_id"], run["task_id"], run["attempt"], run["try_no"])).fetchone()
        return row[0] or 1

    def _budget_used(self, run) -> int:
        """Automatic retries consumed in this chain: its infra failures, excluding shutdown interruptions we caused."""
        return self.conn.execute(
            "SELECT COUNT(*) FROM runs WHERE job_id=? AND task_id=? AND attempt=? AND try_no BETWEEN ? AND ? "
            "AND status='failed' AND failure_kind='infra' AND error NOT LIKE 'worker shut down%'",
            (run["job_id"], run["task_id"], run["attempt"], self._chain_start(run), run["try_no"])).fetchone()[0]

    def _maybe_retry(self, run, *, retryable, delay=None, count_against_cap=True):
        """Must be called inside a transaction, right after the fenced finish (so finish+retry is atomic).
        count_against_cap=False is for interruptions we caused (deploy/shutdown): they don't burn the run's retries."""
        if not retryable or (count_against_cap and self._budget_used(run) > MAX_AUTO_RETRIES):  # includes this failure
            return
        if run["try_no"] - self._chain_start(run) + 1 >= MAX_TOTAL_TRIES:
            # Loop guard for automatic requeues of any cause: repeated restarts must never requeue (and re-bill) a run
            # forever. Counted per chain, so manual retries are never blocked by it.
            log.warning("run %s: reached %d total tries; not retrying", run["id"], MAX_TOTAL_TRIES)
            return
        job = self.conn.execute("SELECT cancel_requested_at FROM jobs WHERE id=?", (run["job_id"],)).fetchone()
        flagged = self.conn.execute("SELECT cancel_requested FROM runs WHERE id=?", (run["id"],)).fetchone()
        if job["cancel_requested_at"] or (flagged and flagged["cancel_requested"]):
            return  # someone asked to stop this job/run: never resurrect it with a retry
        n = self._budget_used(run)
        d = RETRY_BACKOFF_SEC * (2 ** max(n - 1, 0)) if delay is None else delay  # 30s, 60s, ...
        new = db.enqueue_retry(self.conn, run, delay_sec=d)
        log.info("run %s: enqueued retry %s in %.0fs", run["id"], new, d)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    db.init()
    asyncio.run(Worker().run_forever())


if __name__ == "__main__":
    main()
