"""Web UI + JSON API: `uvicorn app.web:app`.

UI pages use the Google-login session cookie. The JSON API under /api accepts either that session or
`Authorization: Bearer <token>` (API_TOKENS), so jobs can be started from scripts.
The web process never runs rollouts. It only reads and writes the database; the worker does the work.
"""
import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path

from authlib.integrations.starlette_client import OAuth
from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from starlette.middleware.sessions import SessionMiddleware

from . import config, db, qa, sandbox, tasks

app = FastAPI(title="Rollout Platform")
app.add_middleware(SessionMiddleware, secret_key=config.SESSION_SECRET, https_only=config.SESSION_HTTPS_ONLY, max_age=7 * 24 * 3600)
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
templates.env.filters["ts"] = lambda t: datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC") if t else ""
templates.env.filters["dur"] = lambda r: (f"{int(((r['finished_at'] or time.time()) - r['started_at']) // 60)}m "
                                         f"{int(((r['finished_at'] or time.time()) - r['started_at']) % 60)}s") if r["started_at"] else ""

oauth = OAuth()
if config.GOOGLE_CLIENT_ID:
    oauth.register("google", client_id=config.GOOGLE_CLIENT_ID, client_secret=config.GOOGLE_CLIENT_SECRET,
                   server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
                   client_kwargs={"scope": "openid email profile"})


@app.on_event("startup")
def startup():
    db.init()
    tasks.sync_from_source()  # registers the static task directories (fast: just reads task.toml/instruction.md)
    with db.connect() as c:
        db.backfill_usage(c)    # usage for runs recorded before tokens/cost were stored


def conn():
    c = db.connect()
    try:
        yield c
    finally:
        c.close()


# ---------------- auth ----------------

class LoginRequired(Exception):
    pass


@app.exception_handler(LoginRequired)
async def _login_redirect(request: Request, exc: LoginRequired):
    return RedirectResponse(f"/login?next={request.url.path}", status_code=303)


def ui_user(request: Request) -> str:
    email = request.session.get("email")
    if not email or not config.email_allowed(email):
        raise LoginRequired()
    return email


def api_user(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer ") and auth[7:].strip() in config.API_TOKENS:
        return "api-token"
    email = request.session.get("email")
    if email and config.email_allowed(email):
        return email
    raise HTTPException(401, "login or bearer token required")


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/", error: str = ""):
    return templates.TemplateResponse(request, "login.html", {"next": next, "error": error,
                                      "google": bool(config.GOOGLE_CLIENT_ID), "dev": config.DEV_LOGIN})


@app.get("/auth/google")
async def auth_google(request: Request, next: str = "/"):
    request.session["next"] = next if next.startswith("/") else "/"
    redirect_uri = (config_public_url() or str(request.base_url).rstrip("/")) + "/auth/callback"
    return await oauth.google.authorize_redirect(request, redirect_uri)


def config_public_url() -> str:
    import os
    return os.environ.get("PUBLIC_URL", "").rstrip("/")


@app.get("/auth/callback")
async def auth_callback(request: Request):
    token = await oauth.google.authorize_access_token(request)
    info = token.get("userinfo") or {}
    email = (info.get("email") or "").lower()
    # email_verified matters: without it, anyone could claim an @ambitus.ai address they don't control.
    if not info.get("email_verified") or not config.email_allowed(email):
        request.session.clear()
        return RedirectResponse(f"/login?error=Access+restricted:+{email or 'unknown'}+is+not+allowed", status_code=303)
    request.session["email"] = email
    return RedirectResponse(request.session.pop("next", "/"), status_code=303)


@app.post("/auth/dev")
def auth_dev(request: Request, email: str = Form(...), next: str = Form("/")):
    if not config.DEV_LOGIN:
        raise HTTPException(404)
    if not config.email_allowed(email):
        return RedirectResponse(f"/login?error={email}+is+not+allowed", status_code=303)
    request.session["email"] = email.lower()
    return RedirectResponse(next if next.startswith("/") else "/", status_code=303)


@app.get("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


# ---------------- shared query helpers ----------------

def list_tasks(c, environment: str | None = None):
    q = "SELECT task_id, environment, name, description, difficulty, latest_version FROM tasks"
    # generated QA tasks (environment "qa") are internal: never listed or offered for rollout jobs
    rows = c.execute(q + (" WHERE environment=?" if environment else " WHERE environment != 'qa'") + " ORDER BY task_id",
                     (environment,) if environment else ()).fetchall()
    return [{**dict(r), "versions": tasks.versions(c, r["task_id"])} for r in rows]


def get_job(c, job_id: str):
    job = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if not job:
        raise HTTPException(404, "job not found")
    runs = c.execute("SELECT * FROM runs WHERE job_id=? ORDER BY task_id, attempt, try_no", (job_id,)).fetchall()
    return job, runs, db.job_summary(runs, bool(job["cancel_requested_at"]))


RUN_FIELDS = ("id", "job_id", "task_id", "task_version", "attempt", "try_no", "retry_of", "status", "failure_kind",
              "error", "reward", "created_at", "started_at", "finished_at", "cancel_requested", "worker_id")


def run_json(r, full=False):
    d = {k: r[k] for k in RUN_FIELDS}
    d["duration_sec"] = round((r["finished_at"] or time.time()) - r["started_at"], 1) if r["started_at"] else None
    d["transcript_url"] = f"/api/runs/{r['id']}/transcript"
    if full:
        d["log_tail"] = r["log_tail"]
        d["files"] = run_files(r)
    return d


def with_criterion_text(conn, run, report):
    """Each grader row shows the rubric sentence, not only its id. Visual rows already carry `text`;
    programmatic rows written by older grade.py do not, so those come from the task version's rubric."""
    if not report or not isinstance(report.get("results"), list):
        return report
    missing = [c for c in report["results"] if isinstance(c, dict) and not c.get("text")]
    texts = {}
    if missing:
        try:
            path, _ = tasks.resolve(conn, run["task_id"], run["task_version"])
            rubric = json.loads((Path(path) / "tests" / "rubric.json").read_text())
            texts = {c["id"]: c.get("text", "") for c in rubric.get("criteria", []) if isinstance(c, dict) and c.get("id")}
        except (OSError, json.JSONDecodeError, TypeError, KeyError):
            texts = {}
    for c in missing:
        c["text"] = texts.get(c.get("id"), "")
    return report


def trial_path(r) -> Path | None:
    """Where the run's Harbor trial lives: recorded when it finishes; while running, the worker's fixed layout
    (data/runs/<run_id>/<task>__<run_id>), where Harbor's live stream writes the transcript as the agent works."""
    if r["trial_dir"]:
        return Path(r["trial_dir"])
    p = config.RUNS_DIR / r["id"] / f"{r['task_id']}__{r['id']}"
    return p if p.exists() else None


def live_log(r, n: int = 6000) -> str:
    """Tail of the harbor process output for a run in progress."""
    p = config.RUNS_DIR / r["id"] / "harbor.log"
    try:
        with open(p, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - n))
            return f.read().decode(errors="replace")
    except OSError:
        return ""


def run_files(r) -> list[str]:
    tp = trial_path(r)
    if not tp or not tp.exists():
        return []
    root = tp
    return sorted(str(p.relative_to(root)) for p in root.rglob("*")
                  if p.is_file() and "/sessions/" not in f"/{p.relative_to(root)}")


def load_json(path: Path):
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None


_IMG_BLOCK = re.compile(r'"source"\s*:\s*\{[^{}]*?"data"\s*:\s*"([A-Za-z0-9+/=]{100,})"')


def _display_result(content) -> dict:
    """Tool result for the run page: screenshots the agent looked at become inline images; base64 is not dumped."""
    text = content if isinstance(content, str) else json.dumps(content)
    m = _IMG_BLOCK.search(text[:2_000_000])
    if not m:
        return {"text": text, "image": None}
    media = "image/jpeg" if m.group(1).startswith("/9j/") else "image/png"
    return {"text": "", "image": f"data:{media};base64,{m.group(1)}"}


def transcript_for(r):
    """ATIF trajectory if the agent produced one (live-streamed while running), else the agent's raw log."""
    tp = trial_path(r)
    if not tp:
        return None, None
    agent_dir = tp / "agent"
    traj = load_json(agent_dir / "trajectory.json")
    if traj:
        return "trajectory", traj
    for name in ("oracle.txt", "claude-code.txt"):
        if (agent_dir / name).exists():
            return "text", (agent_dir / name).read_text(errors="replace")[-200_000:]
    return None, None


def create_job_from(c, user: str, task_ids: list[str], model: str, n_attempts: int,
                    task_versions: dict | None = None) -> str:
    if not task_ids:
        raise HTTPException(400, "choose at least one task")
    if not 1 <= n_attempts <= 10:
        raise HTTPException(400, "n_attempts must be 1-10")
    q = ",".join("?" * len(task_ids))
    if c.execute(f"SELECT 1 FROM tasks WHERE environment='qa' AND task_id IN ({q})", task_ids).fetchone():
        raise HTTPException(400, "QA tasks can't be used in rollout jobs")
    if model == "oracle":
        agent = "oracle"
    elif model in config.MODELS:
        agent = config.AGENT
    else:
        raise HTTPException(400, f"unknown model {model}; choose one of {config.MODELS + ['oracle']}")
    try:
        return db.create_job(c, created_by=user, agent=agent, model=model, task_ids=task_ids, n_attempts=n_attempts,
                             task_versions=task_versions)
    except ValueError as e:
        raise HTTPException(400, str(e))


# ---------------- JSON API ----------------

class JobIn(BaseModel):
    task_ids: list[str]
    model: str = config.MODELS[0] if config.MODELS else "oracle"
    n_attempts: int = Field(1, ge=1, le=10)
    task_versions: dict[str, int] = {}   # optional per task; default = latest version


@app.get("/api/tasks")
def api_tasks(environment: str | None = None, user=Depends(api_user), c=Depends(conn)):
    return list_tasks(c, environment)


@app.get("/api/tasks/{task_id}")
def api_task(task_id: str, user=Depends(api_user), c=Depends(conn)):
    r = c.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
    if not r:
        raise HTTPException(404, "task not found")
    out = {k: r[k] for k in ("task_id", "environment", "name", "description", "difficulty", "instruction", "task_toml",
                             "latest_version")}
    out["versions"] = [dict(v) for v in c.execute(
        "SELECT version, created_at FROM task_releases WHERE task_id=? ORDER BY version DESC", (task_id,))]
    return out


@app.post("/api/jobs", status_code=201)
def api_create_job(body: JobIn, user=Depends(api_user), c=Depends(conn)):
    job_id = create_job_from(c, user, body.task_ids, body.model, body.n_attempts, body.task_versions)
    return api_job(job_id, user, c)


@app.get("/api/jobs")
def api_jobs(user=Depends(api_user), c=Depends(conn)):
    return [dict(j) for j in c.execute("SELECT * FROM jobs ORDER BY created_at DESC LIMIT 100")]


@app.get("/api/jobs/{job_id}")
def api_job(job_id: str, user=Depends(api_user), c=Depends(conn)):
    job, runs, summary = get_job(c, job_id)
    return {**dict(job), **summary, "runs": [run_json(r) for r in runs]}


@app.post("/api/jobs/{job_id}/cancel")
def api_cancel(job_id: str, user=Depends(api_user), c=Depends(conn)):
    get_job(c, job_id)
    db.cancel_job(c, job_id)
    return api_job(job_id, user, c)


@app.get("/api/runs/{run_id}")
def api_run(run_id: str, user=Depends(api_user), c=Depends(conn)):
    r = c.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
    if not r:
        raise HTTPException(404, "run not found")
    d = run_json(r, full=True)
    d["report"] = with_criterion_text(c, r, load_json(Path(r["trial_dir"]) / "verifier" / "report.json") if r["trial_dir"] else None)
    return d


@app.post("/api/runs/{run_id}/retry", status_code=201)
def api_retry(run_id: str, user=Depends(api_user), c=Depends(conn)):
    try:
        new_id = db.manual_retry(c, run_id)
    except LookupError:
        raise HTTPException(404, "run not found")
    except ValueError as e:
        raise HTTPException(409, str(e))
    return api_run(new_id, user, c)


@app.get("/api/runs/{run_id}/transcript")
def api_transcript(run_id: str, user=Depends(api_user), c=Depends(conn)):
    r = c.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
    if not r:
        raise HTTPException(404, "run not found")
    kind, data = transcript_for(r)
    if kind is None:
        raise HTTPException(404, "no transcript (yet)")
    return JSONResponse(data) if kind == "trajectory" else JSONResponse({"text": data})


def any_user(request: Request) -> str:
    """Session (browser) or bearer token (scripts)."""
    try:
        return api_user(request)
    except HTTPException:
        return ui_user(request)  # raises LoginRequired -> redirect for browsers


@app.get("/runs/{run_id}/files/{path:path}")
def run_file(run_id: str, path: str, user=Depends(any_user), c=Depends(conn)):
    r = c.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
    tp = trial_path(r) if r else None
    if not tp:
        raise HTTPException(404)
    root = tp.resolve()
    f = (root / path).resolve()
    if not f.is_relative_to(root) or not f.is_file():  # no ../ escapes
        raise HTTPException(404)
    mt = "text/plain; charset=utf-8" if f.suffix in (".txt", ".log", ".jsonl", ".md", ".py", ".sh") else None
    return FileResponse(f, media_type=mt)


# ---------------- spec-path aliases ----------------
# The spec names the API as POST /jobs, GET /jobs/{id}, GET /runs/{id}, GET /runs/{id}/transcript.
# Those paths work too: GET /jobs/{id} and /runs/{id} serve JSON to API clients (bearer token or
# Accept: application/json) and the HTML page to browsers.

def wants_json(request: Request) -> bool:
    accept = request.headers.get("accept", "")
    return request.headers.get("authorization", "").lower().startswith("bearer ") or (
        "application/json" in accept and "text/html" not in accept)


@app.post("/jobs", status_code=201)
def spec_create_job(body: JobIn, request: Request, c=Depends(conn)):
    return api_create_job(body, api_user(request), c)


@app.get("/runs/{run_id}/transcript")
def spec_transcript(run_id: str, request: Request, c=Depends(conn)):
    return api_transcript(run_id, api_user(request), c)


# ---------------- UI ----------------

@app.get("/")
def home(user=Depends(ui_user)):
    return RedirectResponse(f"/environments/{config.ENVIRONMENT_NAME}", status_code=303)


@app.get("/environments/{environment}", response_class=HTMLResponse)
def environment_page(environment: str, request: Request, user=Depends(ui_user), c=Depends(conn)):
    return templates.TemplateResponse(request, "environment.html", {
        "user": user, "environment": environment, "tasks": list_tasks(c, environment),
        "models": config.MODELS + ["oracle"]})


@app.get("/tasks/{task_id}", response_class=HTMLResponse)
def task_page(task_id: str, request: Request, user=Depends(ui_user), c=Depends(conn)):
    t = api_task(task_id, user, c)
    return templates.TemplateResponse(request, "task.html", {"user": user, "t": t})


@app.post("/jobs/new")
async def ui_create_job(request: Request, user=Depends(ui_user), c=Depends(conn)):
    form = await request.form()
    task_ids = form.getlist("task_ids")
    versions = {t: int(form[f"version_{t}"]) for t in task_ids if form.get(f"version_{t}")}   # picker; default latest
    job_id = create_job_from(c, user, task_ids, form.get("model", ""), int(form.get("n_attempts", 1)), versions)
    return RedirectResponse(f"/jobs/{job_id}", status_code=303)


@app.get("/jobs", response_class=HTMLResponse)
def jobs_page(request: Request, user=Depends(ui_user), c=Depends(conn)):
    rows = []
    for j in c.execute("SELECT * FROM jobs WHERE kind='rollout' ORDER BY created_at DESC LIMIT 100").fetchall():
        _, _, s = get_job(c, j["id"])
        rows.append((j, s))
    return templates.TemplateResponse(request, "jobs.html", {"user": user, "rows": rows})


@app.get("/jobs/{job_id}", response_class=HTMLResponse)
def job_page(job_id: str, request: Request, c=Depends(conn)):
    if wants_json(request):
        return JSONResponse(api_job(job_id, api_user(request), c))
    user = ui_user(request)
    job, runs, summary = get_job(c, job_id)
    latest_try = {}
    for r in runs:
        k = (r["task_id"], r["attempt"])
        latest_try[k] = max(latest_try.get(k, 0), r["try_no"])
    qa_reports = qa.reports_for_job(c, job_id)
    qa_of = c.execute("SELECT id FROM qa_reports WHERE qa_job_id=?", (job_id,)).fetchone()
    return templates.TemplateResponse(request, "job.html", {
        "user": user, "job": job, "runs": runs, "s": summary, "latest_try": latest_try,
        "qa_eligible": qa.eligible_tasks(c, job_id) if job["kind"] == "rollout" else [],
        "qa_reports": qa_reports, "qa_of": qa_of["id"] if qa_of else None,
        "models": config.MODELS})


@app.post("/jobs/{job_id}/cancel")
def ui_cancel(job_id: str, request: Request, c=Depends(conn)):
    """Spec path POST /jobs/{id}/cancel: JSON for API clients, redirect back to the job page for the UI button."""
    if wants_json(request):
        return JSONResponse(api_cancel(job_id, api_user(request), c))
    ui_user(request)
    get_job(c, job_id)
    db.cancel_job(c, job_id)
    return RedirectResponse(f"/jobs/{job_id}", status_code=303)


@app.post("/runs/{run_id}/retry")
def ui_retry(run_id: str, request: Request, c=Depends(conn)):
    """Manual retry: JSON for API clients (like POST /jobs/{id}/cancel), redirect to the new run for the UI button."""
    if wants_json(request):
        return JSONResponse(api_retry(run_id, api_user(request), c), status_code=201)
    ui_user(request)
    try:
        new_id = db.manual_retry(c, run_id)
    except LookupError:
        raise HTTPException(404, "run not found")
    except ValueError as e:
        raise HTTPException(409, str(e))
    return RedirectResponse(f"/runs/{new_id}", status_code=303)


@app.get("/runs/{run_id}", response_class=HTMLResponse)
def run_page(run_id: str, request: Request, c=Depends(conn)):
    if wants_json(request):
        return JSONResponse(api_run(run_id, api_user(request), c))
    user = ui_user(request)
    r = c.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
    if not r:
        raise HTTPException(404, "run not found")
    related = c.execute("SELECT id, try_no, status, failure_kind FROM runs WHERE job_id=? AND task_id=? AND attempt=? "
                        "ORDER BY try_no", (r["job_id"], r["task_id"], r["attempt"])).fetchall()
    kind, transcript = transcript_for(r)
    if kind == "trajectory":  # HTML only: show screenshots inline (the API returns the raw trajectory)
        for st in transcript.get("steps") or []:
            for res in (st.get("observation") or {}).get("results") or []:
                res["display"] = _display_result(res.get("content"))
    report = with_criterion_text(c, r, load_json(Path(r["trial_dir"]) / "verifier" / "report.json") if r["trial_dir"] else None)
    can_retry = r["status"] in db.TERMINAL and r["try_no"] == max(x["try_no"] for x in related)
    files = run_files(r)
    media = [{"path": f, "size": (trial_path(r) / f).stat().st_size} for f in files
             if f.startswith("artifacts/") and f.lower().endswith((".png", ".jpg", ".jpeg", ".mp4"))]
    return templates.TemplateResponse(request, "run.html", {
        "user": user, "r": r, "related": related, "files": files, "report": report,
        "tkind": kind, "transcript": transcript, "can_retry": can_retry, "media": media,
        "live_log": live_log(r) if r["status"] == "running" else ""})


@app.get("/privacy", response_class=HTMLResponse)
def privacy(request: Request):
    return templates.TemplateResponse(request, "privacy.html", {"user": request.session.get("email")})


async def sandboxes_view(c) -> dict:
    """Live Daytona sandboxes carrying our label, joined to the runs that own them, plus running runs that have
    no sandbox (yet). Read straight from the Daytona API, so this is ground truth, not our DB's opinion."""
    error = None
    try:
        boxes = await sandbox.list_detailed()
    except Exception as e:  # noqa: BLE001 - show the problem on the page instead of failing it
        boxes, error = [], f"{type(e).__name__}: {e}"
    run_ids = [b["run_id"] for b in boxes if b["run_id"]]
    running = c.execute("SELECT id, job_id, task_id, attempt, try_no, status, started_at FROM runs WHERE status='running'").fetchall()
    rows = {r["id"]: dict(r) for r in running}
    if run_ids:
        q = ",".join("?" * len(run_ids))
        rows.update({r["id"]: dict(r) for r in c.execute(
            f"SELECT id, job_id, task_id, attempt, try_no, status, started_at FROM runs WHERE id IN ({q})", run_ids)})
    for b in boxes:
        b["run"] = rows.get(b["run_id"])
    with_box = set(run_ids)
    waiting = [dict(r) for r in running if r["id"] not in with_box]
    return {"label": config.SANDBOX_APP_LABEL, "env": config.HARBOR_ENV_TYPE, "sandboxes": boxes,
            "running_runs_without_sandbox": waiting, "error": error, "as_of": time.time()}


@app.get("/api/sandboxes")
async def api_sandboxes(user=Depends(api_user), c=Depends(conn)):
    return await sandboxes_view(c)


@app.get("/sandboxes", response_class=HTMLResponse)
async def sandboxes_page(request: Request, c=Depends(conn)):
    if wants_json(request):
        api_user(request)
        return JSONResponse(await sandboxes_view(c))
    user = ui_user(request)
    return templates.TemplateResponse(request, "sandboxes.html", {"user": user, "v": await sandboxes_view(c)})


# ---------------- duration / cost dashboard ----------------

_AGG = """COUNT(*) AS runs,
    SUM(r.status='completed') AS completed,
    SUM(r.status='failed') AS failed,
    ROUND(AVG(CASE WHEN r.status='completed' THEN r.reward END), 3) AS mean_reward,
    ROUND(AVG(CASE WHEN r.finished_at IS NOT NULL AND r.started_at IS NOT NULL THEN r.finished_at - r.started_at END), 1) AS mean_duration_sec,
    ROUND(SUM(r.finished_at - r.started_at) / 60.0, 1) AS total_run_minutes,
    ROUND(SUM(COALESCE(r.cost_usd, 0)), 4) AS total_cost_usd,
    ROUND(AVG(r.cost_usd), 4) AS mean_cost_usd,
    SUM(COALESCE(r.input_tokens, 0)) AS input_tokens,
    SUM(COALESCE(r.output_tokens, 0)) AS output_tokens"""


def dashboard_data(c) -> dict:
    """Durations and agent LLM cost (as reported by Harbor; excludes LLM-judge calls). Every try counts toward cost
    and time (retries cost money too); mean reward is over completed runs."""
    rows = lambda q, *a: [dict(x) for x in c.execute(q, a).fetchall()]  # noqa: E731
    return {
        "totals": rows(f"SELECT j.kind AS kind, {_AGG} FROM runs r JOIN jobs j ON j.id = r.job_id GROUP BY j.kind"),
        "by_model": rows(f"SELECT j.model AS model, {_AGG} FROM runs r JOIN jobs j ON j.id = r.job_id "
                         "WHERE j.kind='rollout' GROUP BY j.model ORDER BY total_cost_usd DESC"),
        "by_task": rows(f"SELECT r.task_id AS task_id, {_AGG} FROM runs r JOIN jobs j ON j.id = r.job_id "
                        "WHERE j.kind='rollout' GROUP BY r.task_id ORDER BY r.task_id"),
        "by_task_model": rows(f"SELECT r.task_id AS task_id, j.model AS model, {_AGG} FROM runs r JOIN jobs j ON j.id = r.job_id "
                              "WHERE j.kind='rollout' GROUP BY r.task_id, j.model ORDER BY r.task_id, j.model"),
        "by_job": rows(f"SELECT j.id AS job_id, j.model AS model, j.created_at AS created_at, "
                       "ROUND((MAX(r.finished_at) - MIN(r.started_at)) / 60.0, 1) AS wall_minutes, "
                       f"{_AGG} FROM runs r JOIN jobs j ON j.id = r.job_id WHERE j.kind='rollout' "
                       "GROUP BY j.id ORDER BY j.created_at DESC LIMIT 50"),
    }


@app.get("/dashboard", response_class=HTMLResponse)
def dashboard_page(request: Request, c=Depends(conn)):
    if wants_json(request):
        api_user(request)
        return JSONResponse(dashboard_data(c))
    return templates.TemplateResponse(request, "dashboard.html", {"user": ui_user(request), "d": dashboard_data(c)})


# ---------------- Task QA (spec 2.4) ----------------

class QAIn(BaseModel):
    job_ids: list[str] = []
    task_ids: list[str]
    context: str = ""
    model: str = config.MODELS[0] if config.MODELS else ""


def _create_qa(c, user: str, job_ids: list[str], body: QAIn) -> str:
    if body.model not in config.MODELS:
        raise HTTPException(400, f"unknown model {body.model}; choose one of {config.MODELS}")
    try:
        return qa.create_qa(c, job_ids=job_ids, task_ids=body.task_ids, context=body.context[:4000], model=body.model,
                            created_by=user)
    except LookupError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))


async def _qa_request(request: Request, c, job_ids: list[str] | None):
    """Shared by POST /qa (job_ids in the body) and POST /jobs/{id}/qa (one job from the path).
    JSON for API clients; form post from the UI."""
    if wants_json(request) or request.headers.get("content-type", "").startswith("application/json"):
        user = api_user(request)
        body = QAIn(**(await request.json()))
        qa_id = _create_qa(c, user, job_ids or body.job_ids, body)
        return JSONResponse(qa.report_view(c, qa_id), status_code=201)
    user = ui_user(request)
    form = await request.form()
    body = QAIn(job_ids=form.getlist("job_ids"), task_ids=form.getlist("task_ids"), context=form.get("context", ""),
                model=form.get("model", ""))
    qa_id = _create_qa(c, user, job_ids or body.job_ids, body)
    return RedirectResponse(f"/qa/{qa_id}", status_code=303)


@app.post("/qa")
async def create_qa_multi(request: Request, c=Depends(conn)):
    """Start QA across one or more finished jobs: {"job_ids": [...], "task_ids": [...], "context": "", "model": ...}."""
    return await _qa_request(request, c, None)


@app.post("/jobs/{job_id}/qa")
async def create_qa_route(job_id: str, request: Request, c=Depends(conn)):
    """Start QA of selected tasks in one finished job."""
    return await _qa_request(request, c, [job_id])


@app.get("/qa/new", response_class=HTMLResponse)
def qa_new_page(request: Request, user=Depends(ui_user), c=Depends(conn)):
    """Form reached from the Jobs page: the ticked jobs, the tasks QA-able across them, context and model."""
    job_ids = list(dict.fromkeys(request.query_params.getlist("job_ids")))
    jobs = [dict(j) for j in (c.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone() for jid in job_ids) if j]
    in_jobs: dict[str, list[str]] = {}
    for j in jobs:
        for (t,) in c.execute("SELECT DISTINCT task_id FROM runs WHERE job_id=?", (j["id"],)).fetchall():
            in_jobs.setdefault(t, []).append(j["id"])
    return templates.TemplateResponse(request, "qa_new.html", {
        "user": user, "jobs": jobs, "eligible": qa.eligible_tasks(c, [j["id"] for j in jobs]), "in_jobs": in_jobs,
        "models": config.MODELS})


@app.get("/qa", response_class=HTMLResponse)
def qa_page(request: Request, c=Depends(conn)):
    """Per-task results across all QA runs."""
    if wants_json(request):
        api_user(request)
        return JSONResponse(qa.task_summary(c))
    user = ui_user(request)
    reports = [qa.report_view(c, r["id"]) for r in c.execute("SELECT id FROM qa_reports ORDER BY created_at DESC LIMIT 100")]
    return templates.TemplateResponse(request, "qa.html", {"user": user, "by_task": qa.task_summary(c), "reports": reports})


@app.get("/qa/{qa_id}", response_class=HTMLResponse)
def qa_report_page(qa_id: str, request: Request, c=Depends(conn)):
    try:
        v = qa.report_view(c, qa_id)
    except LookupError:
        raise HTTPException(404, "qa report not found")
    if wants_json(request):
        api_user(request)
        return JSONResponse(v)
    return templates.TemplateResponse(request, "qa_report.html", {"user": ui_user(request), "v": v})


@app.get("/healthz")
def healthz():
    return {"ok": True}
