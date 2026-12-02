"""Task QA (spec 2.4): evaluate *tasks* using rollouts already run in a job.

A QA request (one report) covers one or more finished jobs (e.g. an oracle job plus model jobs, so correct and
incorrect rollouts can be compared) and one or more tasks. **Each task gets its own QA run**: a generated Harbor task
(`qa-<report id>-<task id>`, environment "qa") whose environment bundles every rollout of that one task across the
selected jobs (labeled with job, agent and model) plus the task's own files. The runs go through the normal queue as
one-run jobs, in parallel, and the report collects their flags. A Claude Code agent follows a fixed QA procedure (plus optional user context), inspects the bundle
with shell commands and writes /app/flags.json, which Harbor downloads with the run's deliverables.
"""
import base64
import json
import os
import re
import shutil
import time
from pathlib import Path

from . import config, db
from . import tasks as tasks_mod

SEVERITIES = ("high", "medium", "low")
CATEGORIES = ("resources", "environment", "grader_behavior", "reference_solution", "reward_correctness",
              "instruction_clarity", "infra", "coverage", "spurious_criterion", "check_fidelity", "grading_method")
MAX_FILE_BYTES = 15 * 1024 * 1024   # skip anything bigger (e.g. .blend files, long videos)
SKIP_SUFFIXES = (".blend", ".blend1", ".bphys")
TRIAL_FILES = ("agent/claude-code.txt", "agent/oracle.txt", "agent/exit-code.txt",
               "verifier/report.json", "verifier/programmatic.json", "verifier/grade.log", "verifier/judge.log",
               "verifier/test-stdout.txt", "verifier/reward.txt", "exception.txt")
TASK_FILES = ("instruction.md", "task.toml", "tests", "solution")

QA_DOCKERFILE = """FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends nodejs npm jq git procps ca-certificates curl ffmpeg \\
    && apt-get clean && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY traces/ /qa/
"""

QA_TASK_TOML = """schema_version = "1.4"

[task]
name = "platform/{name}"
version = "1.0.0"
description = "Task QA report {qa_id}"

[environment]
cpus = 1
memory_mb = 2048
storage_mb = 4096
build_timeout_sec = 900.0
network_mode = "public"

[agent]
timeout_sec = 1800

[verifier]
timeout_sec = 120
"""

# The verifier only checks that the agent produced well-formed flags; it does not judge their quality.
QA_TEST_SH = r"""#!/bin/bash
mkdir -p /logs/verifier
python3 - <<'PY'
import json, pathlib
ok, note = False, ""
try:
    flags = json.load(open("/app/flags.json"))
    assert isinstance(flags, list), "top level must be a list"
    for i, f in enumerate(flags):
        for k in ("task_id", "severity", "category", "issue", "evidence", "recommendation"):
            assert k in f, f"flag {i} missing {k}"
        assert f["severity"] in SEVERITIES, f"flag {i}: bad severity {f['severity']}"
        assert f["category"] in CATEGORIES, f"flag {i}: bad category {f['category']}"
        assert isinstance(f["evidence"], list) and f["evidence"], f"flag {i}: evidence must be a non-empty list"
    ok, note = True, f"{len(flags)} flags"
except Exception as e:
    note = f"{type(e).__name__}: {e}"
print(("VALID: " if ok else "INVALID: ") + note)
pathlib.Path("/logs/verifier/reward.txt").write_text("1.0\n" if ok else "0.0\n")
PY
"""

PROCEDURE = """# Task QA

You are a QA engineer reviewing **benchmark tasks** (not the agents that attempted them). Each task asked an AI agent
to build a 3D scene in headless Blender; a grader then scored the result. Your job is to find problems **with the
tasks themselves**: their environment, resources, instructions and grading. Do **not** report on agent quality
(e.g. "the agent should have checked its render"); only report something about an agent if it reveals a problem
with the task.

## What you have (read-only; use shell commands: ls, cat, grep, jq, python3)
`/qa/<task_id>/task/`: the task's own files: `instruction.md` (what the agent was asked), `task.toml` (resources,
timeouts), `tests/rubric.json` (weighted criteria, `programmatic` or `visual`), `tests/checks.py` (code for each
programmatic criterion, function named by criterion id), `tests/grade.py`, `tests/judge.py` (LLM judge for visual
criteria), `tests/test.sh`, `solution/` (the reference "oracle" solution).

`/qa/<task_id>/runs/<run_id>/`: one directory per rollout: every attempt and retry of this task in **each selected
job**. This QA run covers this one task only. Jobs may use different agents/models; the **oracle** agent runs the task's reference solution (known-good).
* `run.json`: job_id, agent, model, status (completed/failed/cancelled), failure_kind (infra/task/timeout), error,
  reward, duration, attempt, try_no, retry_of.
* `result.json`: Harbor's summary (phase timings, exception).
* `agent/trajectory.json` (the agent's full transcript) or `agent/oracle.txt` / `agent/claude-code.txt`.
* `verifier/report.json` (each criterion: passed/failed + judge note), `grade.log`, `judge.log`.
* `harbor.log.txt` (tail of the orchestrator log), `deliverables/` (the rendered image/video the grader saw, if any;
  runs from before deliverables were saved won't have them).

**Screenshots from the rollout.** Images the rollout agent looked at during its run (e.g. its own test renders) are
saved as `agent/screenshots/step-<N>-<k>.png`; the transcript marks each one as `[image: agent/screenshots/...]` at
the step where it was seen. Use them to see what the agent saw at that point.

**Look at the renders.** Your Read tool can view images: open `deliverables/output.png` to see what was actually
produced, e.g. to check a judge verdict, spot magenta (missing) textures, or see whether a criterion is even visible.
For videos, extract frames first, e.g. `ffmpeg -v error -ss 4 -i deliverables/output.mp4 -frames:v 1 /tmp/f4.png`
(the judge samples 0.5 s, 4 s and 8 s), then view them.
`/qa/manifest.json` lists the selected jobs (agent, model) and this task's runs.

## Procedure: do every step for this task
**Step 0, before any analysis:** for each run, read `agent/storyboard.md` (a step-by-step summary of what the agent
did, with `SCREENSHOT` pointers to the images it looked at), then **open every image listed in
`/qa/manifest.json` → `required_images`** (paths relative to `/qa`) with the Read tool (`images_note` says whether that's all of them). These
show what the policy saw while working and what the grader judged; later steps depend on them.

Ignore platform interruptions that say nothing about the task: runs whose error is "worker lost" or "worker shut
down", and cancelled runs (they were stopped on purpose). Their retries are separate runs.

A. **From the rollouts (problems seen in practice):**
1. **resources**: runs killed (exit code 137 / "Killed" / OOM) or timing out → recommend raising `memory_mb`,
   `cpus` or a timeout in task.toml (cite how far runs got).
2. **environment**: missing or broken assets, wrong paths, missing textures (e.g. renders showing magenta),
   build failures.
3. **grader_behavior**: a criterion that always passes regardless, flips between near-identical outputs, or where
   the LLM judge contradicts the programmatic checks.
4. **reference_solution**: if oracle runs exist, the reference should pass every **programmatic** criterion (reward
   1.0 with the judge off). For each criterion the oracle fails, decide whether the grader is wrong or the reference
   solution doesn't satisfy the instruction, and say which. If no oracle run was included, say in one low-severity
   flag that the reference check could not be done.
5. **reward_correctness**: compare high- and low-reward runs (across models and the oracle). **Required:** for each
   task, open (Read tool) the render of the lowest-reward and the highest-reward completed run, and the oracle's if
   present, before writing any reward finding; don't rely on the judge's note alone. Check each criterion's
   pass/fail against what is actually visible: flag **false negatives** (fails on output that visibly satisfies it)
   and **false positives** (passes on output that visibly doesn't). The **total reward** must also make sense: an
   output that visibly fails the task (e.g. blank/black render, wrong object) should not score well.
6. **instruction_clarity**: attempts interpreting a requirement in conflicting ways, pointing to ambiguity.
7. **infra**: repeated sandbox/API errors specific to this task (not platform interruptions, see above).

B. **From the task files (static review of the rubric against the instruction):**
8. **coverage**: list every concrete requirement in instruction.md; flag each one no criterion checks.
9. **spurious_criterion**: flag criteria that check something instruction.md never asked for.
10. **check_fidelity**: read each function in checks.py; flag ones that don't actually test what the criterion text
   says (too weak, gameable, or checking something else).
11. **grading_method**: flag criteria checked the wrong way: visual judge for something checkable in the .blend
   scene data, or programmatic for something only visible in the render.

Review A and B together: use rollout evidence to support static findings (e.g. a criterion that no run, not even the
oracle, ever passes), and the task files to explain rollout findings.
{context}
## Output: write `/app/flags.json`
A JSON list with **one object per issue** (an empty list `[]` if you truly find nothing):
```json
[{{"task_id": "<task id>",
  "severity": "high | medium | low",
  "category": "{categories}",
  "issue": "what is wrong, specifically",
  "evidence": [{{"run_id": "<run id or null>", "file": "<path under /qa/<task_id>/>", "excerpt": "<short quote>"}}],
  "recommendation": "what to change in the task to fix it"}}]
```
Rules: every flag needs at least one piece of evidence quoting the actual file (an instruction line, a rubric id,
a checks.py line, or a log excerpt). Do not invent issues. `high` = makes scores wrong or runs fail (always
`high`: a visibly failed or empty output scoring >= 0.5, a weak run scoring at or above the oracle, the oracle not
reaching full programmatic marks, runs killed by resource limits); `medium` = likely to mislead; `low` = minor.
If one weakness has both a cause in the code and a visible effect on rewards, report it once under
`reward_correctness` and name the cause (e.g. the checks.py function) in the recommendation. Validate the file with `jq . /app/flags.json` before you finish.
"""


def _redact(text: str) -> str:
    for name in ("ANTHROPIC_API_KEY", "DAYTONA_API_KEY", "SESSION_SECRET", "GOOGLE_CLIENT_SECRET"):
        v = os.environ.get(name, "")
        if len(v) >= 8:
            text = text.replace(v, f"<redacted {name}>")
    for t in config.API_TOKENS:
        if len(t) >= 8:
            text = text.replace(t, "<redacted API token>")
    return text


def _copy(src: Path, dst: Path) -> None:
    """Copy one evidence file: skip huge/binary-scene files; redact secrets in text files."""
    if not src.is_file() or src.suffix in SKIP_SUFFIXES or src.stat().st_size > MAX_FILE_BYTES:
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.suffix.lower() in (".png", ".jpg", ".jpeg", ".mp4", ".webp"):
        shutil.copyfile(src, dst)
    else:
        # strip inline base64 blobs (e.g. images in the raw agent log): unreadable for the QA agent and huge
        dst.write_text(_redact(_B64_IN_TEXT.sub(r"\1<base64 omitted>\2", src.read_text(errors="replace"))))


_IMG_EXT = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp", "image/gif": ".gif"}
_B64_IN_TEXT = re.compile(r'(\\?"(?:data|base64)\\?"\s*:\s*\\?")[A-Za-z0-9+/=]{200,}(\\?")')  # plain or JSON-escaped


def _extract_images(node, out_dir: Path, rel_dir: str, stem: str, counter: list) -> object:
    """Recursively replace base64 image blocks ({"type": "image", "source": {"type": "base64", ...}}, possibly
    JSON-encoded inside a string) with a pointer to a file written into out_dir."""
    if isinstance(node, str):
        t = node.lstrip()
        if t.startswith(("{", "[")) and '"base64"' in t[:400]:
            # Claude Code tool results are a JSON block, optionally followed by text such as
            # "\n\n[metadata] {...}" that repeats the image as base64. Parse the leading block; strip blobs in the rest.
            try:
                obj, end = json.JSONDecoder().raw_decode(t)
            except ValueError:
                return _B64_IN_TEXT.sub(r"\1<base64 omitted>\2", node)
            head = json.dumps(_extract_images(obj, out_dir, rel_dir, stem, counter))
            return head + _B64_IN_TEXT.sub(r"\1<base64 omitted>\2", t[end:])
        return node
    if isinstance(node, list):
        return [_extract_images(x, out_dir, rel_dir, stem, counter) for x in node]
    if isinstance(node, dict):
        src = node.get("source") if node.get("type") == "image" else None
        # Claude Code's blocks carry "type" twice in source ("base64", then the media type, e.g. "image/png");
        # JSON parsing keeps the last one, so accept either form.
        stype = src.get("type", "") if isinstance(src, dict) else ""
        if isinstance(src, dict) and src.get("data") and (stype == "base64" or stype.startswith("image/")):
            counter[0] += 1
            media = src.get("media_type") or (stype if stype.startswith("image/") else "image/png")
            name = f"{stem}-{counter[0]}{_IMG_EXT.get(media, '.png')}"
            out_dir.mkdir(parents=True, exist_ok=True)
            try:
                (out_dir / name).write_bytes(base64.b64decode(src["data"]))
            except ValueError:
                return {"type": "text", "text": "[image omitted: undecodable]"}
            return {"type": "text", "text": f"[image: {rel_dir}/{name}]"}
        return {k: _extract_images(v, out_dir, rel_dir, stem, counter) for k, v in node.items()}
    return node


def _copy_trajectory(src: Path, run_dir: Path) -> None:
    """Copy a transcript for the QA agent: screenshots the rollout agent looked at become real image files under
    agent/screenshots/ (viewable with the Read tool) instead of base64 text, keeping the transcript small."""
    try:
        traj = json.loads(src.read_text())
    except (OSError, ValueError):
        return _copy(src, run_dir / "agent" / "trajectory.json")
    shots = run_dir / "agent" / "screenshots"
    for step in traj.get("steps") or []:
        counter = [0]
        stem = f"step-{step.get('step_id', 'x')}"
        obs = step.get("observation") or {}
        for res in obs.get("results") or []:
            res.pop("extra", None)  # duplicates the content (incl. a second base64 copy of each image)
            res["content"] = _extract_images(res.get("content"), shots, "agent/screenshots", stem, counter)
        if step.get("message") is not None:
            step["message"] = _extract_images(step["message"], shots, "agent/screenshots", stem, counter)
    dst = run_dir / "agent" / "trajectory.json"
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(_redact(json.dumps(traj, indent=1)))
    (run_dir / "agent" / "storyboard.md").write_text(_redact(_storyboard(traj)))


def _short(text, n: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


_IMG_POINTER = re.compile(r"\[image: (agent/screenshots/[^\]]+)\]")


def _next_action(steps: list, i: int) -> str:
    """What the agent did right after seeing a screenshot: its next message, or else its next command."""
    nxt = next((s for s in steps[i + 1:] if s.get("source") == "agent"), None)
    if not nxt:
        return ""
    if nxt.get("message"):
        return f' → agent then said: "{_short(nxt["message"], 200)}"'
    tc = (nxt.get("tool_calls") or [{}])[0]
    args = tc.get("arguments") or {}
    return f' → agent then ran {tc.get("function_name", "?")}: {_short(args.get("command") or args.get("file_path") or "", 160)}'


def _storyboard(traj: dict) -> str:
    """A compact, step-ordered text view of a rollout for the QA agent: what the agent said, what it ran, a
    one-line result, and pointers to the screenshots it looked at, each with what the agent said right after."""
    steps = traj.get("steps") or []
    lines = ["# Storyboard", "", "One entry per step. `SCREENSHOT` lines point to images the agent looked at during the run;",
             "open them with the Read tool. Full detail: agent/trajectory.json.", ""]
    for i, st in enumerate(steps):
        who = st.get("source", "?")
        lines.append(f"## Step {st.get('step_id', i + 1)} ({who})")
        if st.get("message"):
            lines.append(f"- says: {_short(st['message'], 600 if who == 'user' else 400)}")
        for tc in st.get("tool_calls") or []:
            args = tc.get("arguments") or {}
            what = args.get("command") or args.get("file_path") or json.dumps(args)
            lines.append(f"- runs {tc.get('function_name')}: {_short(what, 300)}")
        for res in (st.get("observation") or {}).get("results") or []:
            content = res.get("content")
            text = content if isinstance(content, str) else json.dumps(content)
            shots = _IMG_POINTER.findall(text)
            for shot in shots:
                lines.append(f"- SCREENSHOT {shot}{_next_action(steps, i)}")
            rest = _IMG_POINTER.sub("", text)
            if rest.strip() and not shots:
                lines.append(f"- result: {_short(rest, 200)}")
        lines.append("")
    return "\n".join(lines)


MAX_REQUIRED_IMAGES = 30


def _required_images(task_dir: Path) -> tuple[list[str], str]:
    """Images the QA agent must view first: every screenshot the rollout agents saw and every final render. Above
    the cap: final renders plus each run's last screenshot (the rest stay available on demand)."""
    runs_dir = task_dir / "runs"
    if not runs_dir.is_dir():
        return [], "no runs"
    img = (".png", ".jpg", ".jpeg", ".webp")
    shots, finals, last_shot = [], [], []
    for rd in sorted(p for p in runs_dir.iterdir() if p.is_dir()):
        rs = sorted((rd / "agent" / "screenshots").glob("*"), key=lambda p: [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", p.name)]) \
            if (rd / "agent" / "screenshots").is_dir() else []
        rel = lambda p: str(p.relative_to(task_dir.parent))  # noqa: E731 - path as seen under /qa
        shots += [rel(p) for p in rs]
        last_shot += [rel(rs[-1])] if rs else []
        finals += [rel(p) for p in sorted((rd / "deliverables").glob("*")) if p.suffix.lower() in img] if (rd / "deliverables").is_dir() else []
    if len(shots) + len(finals) <= MAX_REQUIRED_IMAGES:
        return shots + finals, f"all {len(shots)} screenshots and {len(finals)} final renders"
    return last_shot + finals, (f"{len(shots)} screenshots + {len(finals)} renders exceed {MAX_REQUIRED_IMAGES}: required = "
                                f"final renders + each run's last screenshot; open others as needed")


def eligible_tasks(conn, job_ids: list[str] | str) -> list[str]:
    """Tasks appearing in the selected jobs whose runs there are all finished (completed, failed or cancelled):
    QA needs the full picture."""
    job_ids = [job_ids] if isinstance(job_ids, str) else list(job_ids)
    if not job_ids:
        return []
    q = ",".join("?" * len(job_ids))
    rows = conn.execute(f"SELECT task_id, status FROM runs WHERE job_id IN ({q})", job_ids).fetchall()
    by_task: dict[str, list[str]] = {}
    for r in rows:
        by_task.setdefault(r["task_id"], []).append(r["status"])
    return sorted(t for t, sts in by_task.items() if all(s in db.TERMINAL for s in sts))


def _sanitized_result(path: Path) -> dict | None:
    try:
        r = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    keep = ("task_name", "exception_info", "verifier_result", "environment_setup", "agent_setup",
            "agent_execution", "verifier", "started_at", "finished_at")
    out = {k: r.get(k) for k in keep}
    ar = r.get("agent_result") or {}
    out["agent_result"] = {k: ar.get(k) for k in ("n_input_tokens", "n_output_tokens", "cost_usd")}
    return out


def build_bundle(conn, qa_id: str, jobs: list[dict], task_id: str, context: str) -> Path:
    """Create the generated QA task directory for ONE task of a report. Returns its path."""
    root = config.DATA_DIR / "qa" / qa_id / task_id
    tmp = root.with_name(root.name + ".tmp")
    shutil.rmtree(tmp, ignore_errors=True)
    traces = tmp / "environment" / "traces"
    by_id = {j["id"]: j for j in jobs}
    manifest = {"jobs": [{"job_id": j["id"], "agent": j["agent"], "model": j["model"]} for j in jobs], "tasks": {}}
    q0 = ",".join("?" * len(by_id))
    used = sorted({r[0] for r in conn.execute(f"SELECT DISTINCT task_version FROM runs WHERE job_id IN ({q0}) AND task_id=?",
                                                 [*by_id, task_id])})
    # the task files of the version the runs used (the newest one if the selected runs span several versions)
    tdir = Path(tasks_mod.resolve(conn, task_id, used[-1] if used else None)[0])
    manifest["task_versions_in_runs"] = used
    for name in TASK_FILES:
        p = tdir / name
        for f in ([p] if p.is_file() else sorted(p.rglob("*")) if p.is_dir() else []):
            _copy(f, traces / task_id / "task" / f.relative_to(tdir))
    q = ",".join("?" * len(by_id))
    runs = conn.execute(f"SELECT * FROM runs WHERE job_id IN ({q}) AND task_id=? ORDER BY job_id, attempt, try_no",
                        [*by_id, task_id]).fetchall()
    manifest["tasks"][task_id] = []
    for r in runs:
        rd = traces / task_id / "runs" / r["id"]
        rd.mkdir(parents=True, exist_ok=True)
        meta = {k: r[k] for k in ("id", "task_version", "attempt", "try_no", "retry_of", "status", "failure_kind", "error",
                                  "reward", "started_at", "finished_at")}
        meta["duration_sec"] = round(r["finished_at"] - r["started_at"], 1) if r["started_at"] and r["finished_at"] else None
        job = by_id[r["job_id"]]
        meta.update(job_id=job["id"], agent=job["agent"], model=job["model"])
        (rd / "run.json").write_text(_redact(json.dumps(meta, indent=2)))
        manifest["tasks"][task_id].append({"run_id": r["id"], "job_id": job["id"], "agent": job["agent"],
                                           "model": job["model"], "attempt": r["attempt"], "try_no": r["try_no"],
                                           "status": r["status"], "failure_kind": r["failure_kind"],
                                           "reward": r["reward"]})
        if r["log_tail"]:
            (rd / "harbor.log.txt").write_text(_redact(r["log_tail"]))
        if not r["trial_dir"] or not Path(r["trial_dir"]).is_dir():
            continue
        trial = Path(r["trial_dir"])
        _copy_trajectory(trial / "agent" / "trajectory.json", rd)
        for rel in TRIAL_FILES:
            _copy(trial / rel, rd / rel)
        res = _sanitized_result(trial / "result.json")
        if res:
            (rd / "result.json").write_text(_redact(json.dumps(res, indent=2, default=str)))
        deliv = trial / "artifacts" / "deliverables"
        if deliv.is_dir():
            for f in sorted(deliv.rglob("*")):
                _copy(f, rd / "deliverables" / f.relative_to(deliv))
        sb = rd / "agent" / "storyboard.md"
        finals = sorted(p.relative_to(rd) for p in (rd / "deliverables").glob("*")) if (rd / "deliverables").is_dir() else []
        if sb.exists():
            sb.write_text(sb.read_text() + "\n## Final deliverables (what the grader saw)\n" +
                          ("\n".join(f"- {p}" for p in finals) or "- none saved") +
                          f"\n\nReward: {r['reward']} · status: {r['status']}"
                          + (f" ({r['failure_kind']}: {_short(r['error'], 200)})" if r['failure_kind'] else "") + "\n")
    manifest["required_images"], manifest["images_note"] = _required_images(traces / task_id)
    (traces / "manifest.json").write_text(json.dumps(manifest, indent=2))
    (tmp / "environment" / "Dockerfile").write_text(QA_DOCKERFILE)
    ctx = f"\n## Additional focus requested by the user\n{context.strip()}\n" if context.strip() else ""
    (tmp / "instruction.md").write_text(PROCEDURE.format(context=ctx, categories=" | ".join(CATEGORIES)))
    (tmp / "task.toml").write_text(QA_TASK_TOML.format(name=f"qa-{qa_id}-{task_id}", qa_id=qa_id))
    (tmp / "tests").mkdir()
    test_sh = QA_TEST_SH.replace("in SEVERITIES", f"in {SEVERITIES!r}").replace("in CATEGORIES", f"in {CATEGORIES!r}")
    (tmp / "tests" / "test.sh").write_text(test_sh)
    (tmp / "tests" / "test.sh").chmod(0o755)
    shutil.rmtree(root, ignore_errors=True)
    tmp.rename(root)  # atomic: never a half-built bundle under the real name
    return root


def create_qa(conn, *, job_ids: list[str], task_ids: list[str], context: str, model: str, created_by: str) -> str:
    """Validate, build the bundle, register the QA task and enqueue its one-run job. Returns the QA report id."""
    job_ids = list(dict.fromkeys(job_ids))  # dedupe, keep order
    if not job_ids:
        raise ValueError("choose at least one job")
    jobs = []
    for jid in job_ids:
        job = conn.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
        if not job:
            raise LookupError(f"job not found: {jid}")
        if job["kind"] != "rollout":
            raise ValueError("QA can only run on rollout jobs")
        jobs.append(dict(job))
    if not task_ids:
        raise ValueError("choose at least one task")
    eligible = set(eligible_tasks(conn, job_ids))
    bad = [t for t in task_ids if t not in eligible]
    if bad:
        raise ValueError(f"not QA-able yet (not in the selected jobs, or runs still in progress): {bad}")
    qa_id = db.new_id()
    now = time.time()
    per_task = []  # (task_id, qa_job_id): one QA run per task, so each gets its own agent, sandbox and time budget
    for task_id in sorted(set(task_ids)):
        path = build_bundle(conn, qa_id, jobs, task_id, context)
        qa_task = f"qa-{qa_id}-{task_id}"
        with db.tx(conn):
            conn.execute("INSERT INTO tasks(task_id, environment, name, description, difficulty, instruction, task_toml, path, updated_at) "
                         "VALUES (?, 'qa', ?, ?, '', ?, ?, ?, ?)",
                         (qa_task, qa_task, f"QA of {task_id} in jobs {', '.join(job_ids)}",
                          (path / "instruction.md").read_text(), (path / "task.toml").read_text(), str(path), now))
        per_task.append((task_id, db.create_job(conn, created_by=created_by, agent=config.AGENT, model=model,
                                                task_ids=[qa_task], n_attempts=1, kind="qa")))
    with db.tx(conn):
        conn.execute("INSERT INTO qa_reports(id, job_id, job_ids, task_ids, context, model, qa_job_id, created_by, created_at) "
                     "VALUES (?,?,?,?,?,?,?,?,?)",
                     (qa_id, job_ids[0], json.dumps(job_ids), json.dumps([t for t, _ in per_task]), context, model,
                      per_task[0][1], created_by, now))
        conn.executemany("INSERT INTO qa_task_runs(qa_id, task_id, qa_job_id) VALUES (?,?,?)",
                         [(qa_id, t, j) for t, j in per_task])
    return qa_id


def validate_flags(flags) -> list[dict]:
    if not isinstance(flags, list):
        raise ValueError("flags.json must be a list")
    out = []
    for i, f in enumerate(flags):
        if not isinstance(f, dict):
            raise ValueError(f"flag {i} is not an object")
        missing = [k for k in ("task_id", "severity", "category", "issue", "evidence", "recommendation") if k not in f]
        if missing:
            raise ValueError(f"flag {i} missing {missing}")
        if f["severity"] not in SEVERITIES or f["category"] not in CATEGORIES:
            raise ValueError(f"flag {i}: bad severity/category {f['severity']}/{f['category']}")
        out.append(f)
    return out


def _task_result(conn, task_id: str, qa_job_id: str) -> dict:
    """One task's QA run: status, flags (read from its downloaded /app/flags.json) or the reason there are none."""
    latest = conn.execute("SELECT * FROM runs WHERE job_id=? ORDER BY try_no DESC LIMIT 1", (qa_job_id,)).fetchone()
    out = {"task_id": task_id, "qa_job_id": qa_job_id, "run_id": latest["id"] if latest else None,
           "status": latest["status"] if latest else "queued", "flags": [], "error": None}
    if latest and latest["status"] in db.TERMINAL:
        if latest["status"] != "completed":
            out["error"] = latest["error"] or f"QA run {latest['status']}"
        else:
            path = Path(latest["trial_dir"] or "") / "artifacts" / "deliverables" / "flags.json"
            try:
                out["flags"] = [{**f, "task_id": task_id} for f in validate_flags(json.loads(path.read_text()))]
            except (OSError, ValueError) as e:
                out["status"], out["error"] = "failed", f"QA agent produced invalid output: {e}"
    order = {s: i for i, s in enumerate(SEVERITIES)}
    out["flags"].sort(key=lambda f: order.get(f["severity"], 9))
    return out


def report_view(conn, qa_id: str) -> dict:
    """A QA report: per-task results (one QA run each) plus an overall status and all flags."""
    rep = conn.execute("SELECT * FROM qa_reports WHERE id=?", (qa_id,)).fetchone()
    if not rep:
        raise LookupError("qa report not found")
    view = {k: rep[k] for k in ("id", "context", "model", "created_by", "created_at")}
    view["job_ids"] = json.loads(rep["job_ids"] or "[]") or [rep["job_id"]]
    view["task_ids"] = json.loads(rep["task_ids"])
    rows = conn.execute("SELECT task_id, qa_job_id FROM qa_task_runs WHERE qa_id=? ORDER BY task_id", (qa_id,)).fetchall()
    view["tasks"] = [_task_result(conn, r["task_id"], r["qa_job_id"]) for r in rows]
    sts = [t["status"] for t in view["tasks"]]
    if any(st in ("queued", "running") for st in sts):
        view["status"] = "running" if any(st == "running" for st in sts) else "queued"
    elif sts and all(st == "completed" for st in sts):
        view["status"] = "completed"
    elif sts and all(st != "completed" for st in sts):
        view["status"] = "failed"
    else:
        view["status"] = "partial"  # some tasks' QA finished, others failed
    view["flags"] = [f for t in view["tasks"] for f in t["flags"]]
    view["error"] = "; ".join(f"{t['task_id']}: {t['error']}" for t in view["tasks"] if t["error"]) or None
    return view


def task_summary(conn) -> dict[str, list[dict]]:
    """Per-task results across all QA reports (for the QA page): task_id -> list of that task's QA results."""
    out: dict[str, list[dict]] = {}
    for rep in conn.execute("SELECT id FROM qa_reports ORDER BY created_at DESC").fetchall():
        v = report_view(conn, rep["id"])
        for t in v["tasks"]:
            out.setdefault(t["task_id"], []).append({"report_id": v["id"], "job_ids": v["job_ids"],
                                                     "created_at": v["created_at"], **t})
    return dict(sorted(out.items()))


def reports_for_job(conn, job_id: str) -> list[dict]:
    rows = conn.execute("SELECT id, job_id, job_ids FROM qa_reports ORDER BY created_at DESC").fetchall()
    return [report_view(conn, r["id"]) for r in rows if job_id in (json.loads(r["job_ids"] or "[]") or [r["job_id"]])]
