# Rollout Platform: Architecture & Design

A hosted service that stores Harbor tasks, runs AI agents against them in Daytona sandboxes, grades the results, and shows everything in a web UI and a JSON API.

---

## P0. Phase 0 walkthrough: Harbor locally

### P0.1 Oracle runs
`harbor run -p tasks/red-cube --agent oracle --env-file .env` (then all tasks, `-n 2`, judge disabled with an empty `ANTHROPIC_API_KEY`).
The **oracle** is Harbor's built-in non-LLM agent: it runs the task's `solution/solve.sh`. For five tasks that script copies the artist's `solution/golden.blend` into `/app` under the required name, relinks textures to `/app/starting_assets`, applies the prompt's output settings from `solve.json` (resolution, f-stop), and renders. For red-cube it builds the scene from code. **Purpose: prove the environment builds and the grader can award full marks.** If the oracle can't get 1.0, model scores on that task are meaningless.

| Task | Oracle reward (judge off) | Notes |
|---|---|---|
| red-cube | 1.0 | 5 m 47 s incl. first image build (~5.5 min) |
| coffee-mug | 1.0 | |
| knife-board | 1.0 | |
| microwave | 1.0 | |
| mushroom-cluster | 1.0 | |
| dynamic-water | 0.8 locally; **fails on Daytona** | Locally: `AgentTimeoutError` at 3600 s (emulation too slow; verifier still ran on what existed). On Daytona: `Oracle solution exited with code 137`: Blender rendered frames 1–2 then the sandbox SIGKILLed it, on all 3 tries; the 48-byte `output.mp4` then crashed the grader. **Confirmed** with an 8 GB rerun (2026-12-01): all 250 frames rendered, **6/6 programmatic checks pass** (programmatic reward 1.0); with the judge on, 0.625 (`rain_ripples` and `camera_and_light` fail visually, consistent with the README). But the render used **54 of the 60-minute agent timeout** on Daytona's 2 CPUs. Task findings: raise `memory_mb` to ~8192, and raise `agent.timeout_sec` (or cut render cost). Exactly the kind of issue the QA agent should flag |

Why judge off: with the LLM judge on, several goldens score < 1 (README: coffee-mug 0.38, microwave 0.48) because the reference scenes don't fully satisfy their own prompts. That's a task-quality finding, not a grader bug.

### P0.2 Real model run
`harbor run -p tasks/red-cube --agent claude-code --model anthropic/claude-sonnet-5-5 --env-file .env` → **reward 0.8**, 3 m 41 s, $0.026. All 4 programmatic checks passed; the judge failed `red_cube_visible` ("renders almost entirely white with only a faint pink tint"). The transcript shows the agent never looked at its render. In a later platform run where the agent *did* open `output.png` to check it, it scored 1.0.

### P0.3 Where everything is (a trial directory)
One `harbor run` = one **job** directory; each rollout inside it = one **trial** directory:
```
jobs/<job-name>/                      ← one harbor job (job-level result.json aggregates trials)
└── <task>__<random-id>/              ← one trial = one rollout
    ├── result.json                   ← timings per phase, exception_info, reward, task checksum
    ├── trial.log                     ← Harbor's own log
    ├── agent/
    │   ├── trajectory.json           ← THE TRANSCRIPT (ATIF: every message, tool call, tool result, tokens, cost)
    │   ├── claude-code.txt           ← raw agent stdout/stream (oracle: oracle.txt)
    │   └── sessions/                 ← the agent's native session files
    └── verifier/
        ├── reward.txt                ← THE REWARD (e.g. "0.8000")
        ├── report.json               ← per-criterion pass/fail with notes (most useful)
        ├── programmatic.json         ← grade.py output
        ├── grade.log, judge.log      ← raw logs of each grading step
        └── test-stdout.txt           ← stdout of test.sh
```
In the platform each run's trial directory is `data/runs/<run_id>/<task>__<run_id>/` (same layout), and the run page renders `trajectory.json` and `report.json`.

The run's phases (from `result.json`): environment setup (build/start sandbox) → agent setup (install claude-code) → agent execution → verifier → teardown (download `/logs`, delete sandbox). **The agent never sees `/tests` or `/solution`**: Harbor uploads tests only after the agent finishes.

### P0.4 What `tests/test.sh` does
The script is **identical for all 6 tasks** (copied from `_shared/` by `tools/sync.sh`). What differs per task is `tests/rubric.json` (deliverables + weighted criteria, each `programmatic` or `visual`) and `tests/checks.py` (one function per programmatic criterion, named by its id).

1. **`grade.py` runs inside Blender** (`blender -b --python grade.py`). It checks the required deliverables exist (else `missing_deliverables`), opens the **agent's saved `.blend`** so `bpy.data` is the agent's actual scene, reads the PNG size from its header / video stats via `ffprobe`, and calls `checks.<id>(ctx)` for each programmatic criterion. Any exception = fail. Writes `programmatic.json`.
2. **`judge.py`** sends the render (or 3 frames of the video at 0.5/4/8 s) plus the visual criteria to `JUDGE_MODEL` (Claude), which must answer strict JSON pass/fail per criterion. Skipped (`passed: null`) if no API key or a deliverable is missing.
3. **Reward** = weight of passed criteria ÷ weight of evaluated criteria; **0** if any deliverable is missing or grade.py crashed. Written to `/logs/verifier/reward.txt`. Every step ends in `|| echo …`, so a reward file is always written.

Example, knife-board: programmatic checks for exact object names (weight 1), UVs within the 0–1 tile (2), the provided wood textures used on ≥5 objects (2), one metallic material shared by ≥4 objects (2), a Sun light + camera (1); visual checks for the slanted base (1), knife order (2), brushed metal (1), framing (1).

How much of each task's reward comes from the (nondeterministic) visual judge:

| Task | Programmatic weight | Visual weight | Judge share |
|---|---|---|---|
| red-cube | 4 | 1 | 20% |
| knife-board | 8 | 5 | 38% |
| mushroom-cluster | 10 | 13 | 57% |
| dynamic-water | 10 | 14 | 58% |
| microwave | 7 | 14 | 67% |
| coffee-mug | 6 | 15 | 71% |

Observations worth raising: the same output can score differently between runs, which is why multiple attempts matter; some programmatic checks are gameable (e.g. `wood_textures` only checks an image name contains "Wood"). Both are good QA-agent material (§P2.4).

---

## P2.4 Task QA mode

**Goal:** evaluate the *task* (environment, resources, instruction, grading), not the agent, using rollouts already run. QA can include **several finished jobs** (e.g. an **oracle** job plus model jobs), so known-good and model rollouts are compared, which checks both the rewards and the environment. **Each task gets its own QA run** (its own agent, sandbox and time budget) that sees every attempt of that task across all selected jobs and models; the runs execute in parallel and one report collects their flags.

### How it works

```mermaid
%%{init: {"flowchart": {"wrappingWidth": 300}}}%%
flowchart LR
    IN["<b>Inputs</b><br/>finished jobs<br/>(oracle + models)<br/>tasks to QA<br/>optional focus"]
    B["<b>Evidence bundle</b><br/>one per task<br/>every rollout: transcript,<br/>screenshots, render,<br/>grader report, reward<br/>task files: instruction,<br/>rubric, checks.py"]
    A["<b>QA agent</b><br/>one per task, in parallel<br/>Claude Code in a sandbox<br/>1 view all images<br/>2 review the rollouts<br/>3 review rubric vs<br/>instruction"]
    OUT["<b>Flags</b><br/>severity, category,<br/>issue, evidence, fix<br/>on the QA report,<br/>job page and /qa"]
    IN --> B --> A --> OUT
```

1. **Start:** tick one or more finished jobs on the **Jobs** page and click **QA selected jobs** (or use the single-job form on a job's page). Pick tasks (only those whose runs in the selected jobs have all finished, **including failed ones**), optional context, and a model. API: `POST /qa {"job_ids": [...], "task_ids": [...], "context": "...", "model": "..."}` (or `POST /jobs/{id}/qa` for one job).
2. **Bundle, per task:** for each selected task, the web process copies every rollout of **that task** in the selected jobs (all attempts, retries and models) plus the task's own files into its own generated Harbor task (`qa-<report>-<task>`). A `qa_task_runs` row links report, task and QA job.
3. **Run, per task:** each goes through the **existing queue** as a one-run job, so the tasks' QA runs execute **in parallel** (up to `MAX_CONCURRENCY`). QA tasks skip the Daytona snapshot because their contents are unique. Queueing, cancel, crash recovery, sandbox cleanup and a readable QA-agent transcript come for free.
4. **Investigate:** each QA agent (Claude Code, which has a shell) follows a **fixed procedure** covering that task's rollouts and files **together**, and writes `/app/flags.json`. The verifier only checks the format. Flags are attributed to the task whose run produced them.
5. **Results:** one report with **per-task status** (queued / running / completed / failed) and flags, plus an overall status (`partial` if some tasks' QA failed). Shown on the **report page** (with each task's QA-agent transcript), the **job page** of every included job, and the **QA page (`/qa`)**, which shows per-task results across all QA runs.

**Why one run per task:** each task gets the agent's full context window and 30-minute budget (one shared session gets thinner as tasks are added), tasks run in parallel, and one task's QA failing doesn't lose the others' results. The cost is one sandbox and setup per task; cross-task patterns aren't seen in a single run.

### Inputs
| Input | Where it comes from | Why |
|---|---|---|
| `run.json` per rollout | DB: job, agent, model, status, failure kind, error, reward, duration, attempt/try/retry_of | What happened, and whose run it was (oracle vs model) |
| `agent/trajectory.json` (or oracle/claude-code log) | Harbor trial dir; images the agent viewed are extracted to `agent/screenshots/` and replaced by `[image: …]` pointers (base64 removed) | What the agent did, and what it saw at each step |
| `verifier/report.json`, `grade.log`, `judge.log` | Harbor trial dir | Every criterion's verdict and the judge's reasoning |
| `result.json` (trimmed), `harbor.log.txt` | Harbor trial dir / DB | Exceptions, timings, kills |
| `deliverables/output.png` / `.mp4` | `/app` downloaded from the sandbox | What the grader saw; the agent views images and extracts video frames with ffmpeg |
| `task/`: instruction.md, task.toml, rubric.json, checks.py, grader, solution | The task directory | To check the rubric against the instruction and the code against the rubric |
| Optional context | The user | Extra focus, appended to the procedure |

### What the procedure checks: 6 categories (one agent reviews rollouts and task files together)
Each issue goes in exactly one category, the one that says **what to fix**. (Consolidated from an earlier 11 whose overlaps made the agent misfile issues; old reports' flags are mapped to the new categories for display.)

| Category | Looks for | Typical fix |
|---|---|---|
| `environment` | The sandbox can't support the task: runs killed (exit 137 / OOM) or timing out, missing/broken assets, magenta textures, build failures, task-specific sandbox/API errors (platform interruptions like "worker lost" are ignored) | Raise `memory_mb` / `cpus` / timeout in task.toml; fix assets or Dockerfile |
| `reference_solution` | The oracle (known-good) can't get full marks because the **reference** doesn't satisfy the instruction; models scoring at or above the oracle (rewards above the reference aren't meaningful) | Fix the reference solution (or relax the criterion) |
| `grading_accuracy` | Verdicts **wrong or unstable**: false positives (a blank render scoring 0.23), false negatives, criteria flipping between near-identical outputs (incl. the same oracle scene), judge contradicting the programmatic checks. Renders of the lowest/highest-reward runs and the oracle must be opened first | Fix the criterion or the judge prompt |
| `rubric_coverage` | Rubric vs instruction: requirements **no criterion checks**, and criteria checking things **never asked for** | Add or remove criteria |
| `check_design` | A criterion **checked badly**: `checks.py` code weaker than its text (gameable), or the wrong method (judge for something in the scene data, or a visual criterion the camera can't show) | Strengthen the check or switch method |
| `instruction_clarity` | Requirements that attempts interpret in conflicting ways | Clarify the instruction |

Agent behavior is deliberately **out of scope**: we QA the task, not the model. Every flag must quote evidence (an instruction line, a rubric id, a `checks.py` line, or a run's file excerpt).

### Output
```json
{"task_id": "dynamic-water", "severity": "high", "category": "resources",
 "issue": "All 3 oracle attempts were SIGKILLed (exit 137) after rendering 2 of 250 frames",
 "evidence": [{"run_id": "79f80ade6dd4", "file": "runs/79f80ade6dd4/agent/oracle.txt", "excerpt": "165 Killed blender -b ..."}],
 "recommendation": "Raise [environment] memory_mb in task.toml from 4096 to ~8192"}
```
`high` = makes scores wrong or runs fail; `medium` = likely to mislead; `low` = minor. Invalid or missing output shows as "QA agent produced invalid output", with the QA agent's transcript linked.

**Bundle safety:** agent session files are never copied, `result.json` is trimmed to safe fields, `.blend`/physics caches and files > 15 MB are skipped, and every copied text file is scanned for our actual API key/token values, which are redacted.

**Code:** `app/qa.py` (eligibility, per-task bundle, procedure, validation, report and per-task views; `qa_task_runs` table), routes in `app/web.py` (`POST /qa`, `POST /jobs/{id}/qa`, `GET /qa/new`, `GET /qa`, `GET /qa/{id}`), templates `qa_new.html`, `qa.html`, `qa_report.html`, the QA section of `job.html` and the checkboxes on `jobs.html`.

### Results so far (production)
*Category names below are from the 11-category era: `resources`/`infra`→`environment`; `grader_behavior`/`reward_correctness`→`grading_accuracy`; `coverage`/`spurious_criterion`→`rubric_coverage`; `check_fidelity`/`grading_method`→`check_design`.*

| QA | Jobs | Outcome |
|---|---|---|
| `97e692df3b1c` dynamic-water | oracle job `be7d5391b5e0` | **high `resources`**: oracle killed (exit 137) in all 3 attempts → raise `memory_mb` (the spec's own example; independently confirmed by our 8 GB rerun). Also `check_fidelity` (`subsurf_unapplied` only checks a modifier exists, verified in code), `coverage`, `instruction_clarity`. ~3.5 min, $0.07 |
| `01c5055dede0` knife-board | Sonnet job `6590c3b96ea0` | **high `grading_method`**: knife order/slant/position are checkable in the scene data but only judged visually, and the judge's notes contradicted each other across runs. `check_fidelity`: `aluminum_material`, `uv_unwrapped`, `wood_textures` too weak (verified in code). $0.07 |
| `e420667e625e` red-cube | Sonnet job `68cd9096aad9` | Viewed the render successfully. `check_fidelity`: `camera_and_light` only checks existence; `coverage`: visibility only judged visually. (Flagged our own kill-test interruptions as `infra`; the procedure now ignores platform interruptions.) $0.05 |
| `1b066b46d723` red-cube (multi-job) | oracle `b81b29de0dcd` + Sonnet `68cd9096aad9` | Both jobs bundled and labeled. Found that a run with an **entirely black render scored 0.8** (4/4 programmatic checks pass on the scene file; only the judge caught it), but opened no renders and rated it `low` / `check_fidelity`. $0.05 |
| `8b6998b6a10e` red-cube (rerun, tightened procedure) | same | Opened the black render; stated "a run with an entirely black render got 0.8" with the `checks.py` line as evidence; fix: frustum + light-energy checks. Rated `medium` / `check_fidelity` although the procedure says such cases are `high` / `reward_correctness`, and didn't open the highest-reward/oracle renders. **Lesson: prompt rules guide but don't guarantee; objective anomalies (reward ≥ 0.5 with failed visual criteria, oracle < 1.0, exit 137) are better computed in code and flagged deterministically, leaving the agent to explain causes and find what code can't.** $0.05 |

---

## P3. Beyond the spec ("if you finish early")

| Idea from the spec | Status | How |
|---|---|---|
| Enforce the per-task timeout from task.toml on the platform side | ✅ | Platform deadline per run = the task's build + agent + verifier timeouts + slack; a Harbor that hangs past it is killed and retried as infra (§10) |
| Simple duration/cost dashboard | ✅ | `/dashboard` (HTML, or JSON with a bearer token): totals, by model, by task, by job. Each run stores the agent's tokens and cost from Harbor's `result.json` when it finishes (existing runs backfilled at startup). Every try counts toward time and cost; mean reward is over completed runs; QA spend is shown separately. Excludes the LLM judge's calls (Harbor doesn't report them) |
| Live log streaming from the sandbox while a run is in progress | ✅ | Harbor's built-in streaming (`environment.stream = true`): during the agent phase it re-downloads the agent's transcript over SSH every 2 s into the run's folder. The run page shows that live transcript plus the tail of the Harbor log, refreshing every 5 s; `GET /runs/{id}/transcript` returns the live transcript too. Needs the SSH client in the image |
| "Snapshots" pinning a named set of task versions | ✅ (versions) / ❌ (named sets) | Built as automatic task versions (`v1`, `v2`, … created when a task's contents change, each stored once); jobs default to the latest version and can pin older ones per task; runs record their version (§5). Not built: saving a named set of versions ("blender-v1") for reuse |

---

## 1. Vocabulary

| Spec term | Meaning | In this system |
|---|---|---|
| Environment | A sandbox image definition (Dockerfile + assets) | `blender` (headless Blender 4.5.7). Shared by all 6 tasks |
| Task | Instruction + environment + grader (+ oracle solution) | A directory `tasks/<task_id>/` shipped in the image, stored as versions `v1`, `v2`, … + rows in `tasks` / `task_releases` |
| Job | A batch: chosen tasks × N attempts with a model | A row in `jobs` |
| Run / rollout | One attempt at one task | A row in `runs`, executed as one `harbor trial start` |
| Try | A re-execution of the same attempt after an infra failure | A new `runs` row with `try_no+1`, linked by `retry_of` |
| Oracle | Harbor's built-in agent that runs the reference `solution/solve.sh` | Selectable as the model "oracle". Validates task and grader, and costs no LLM API calls |

---

## 2. Architecture

```mermaid
flowchart TB
    U[Browser<br/>Google login] -->|HTTPS| W
    S[Script / curl<br/>Bearer token] -->|HTTPS| W
    subgraph FLY[Fly machine: orchestration only]
      W[web process<br/>FastAPI: UI + JSON API]
      K[worker process<br/>claim · heartbeat · reap]
      H[harbor trial start<br/>one subprocess per run<br/>~400 MB each]
      subgraph VOL[Volume /data]
        DB[(SQLite WAL<br/>platform.db)]
        RS[run artifacts<br/>runs/&lt;run_id&gt;/]
      end
      W <-->|read/write| DB
      K <-->|claim, lease, results| DB
      W -->|read files| RS
      K -->|spawns, signals, kills| H
      TD[task versions<br/>data/tasks/&lt;id&gt;/vN]
      H -->|reads task| TD
      H -->|writes transcript,<br/>grades, deliverables| RS
    end
    subgraph DAY[Daytona sandbox: one per run, all the heavy compute]
      AG[Claude Code CLI<br/>agent's tool calls]
      BL[Blender 4.5.7<br/>blender -b --python]
      GR[tests/test.sh<br/>grade.py + judge.py]
      AG --> BL
    end
    H -->|Daytona API: create from snapshot,<br/>upload, exec, download, delete| DAY
    AG -->|model calls| A[Anthropic API]
    GR -->|LLM judge| A
```

ASCII version (for a terminal or whiteboard):

```
 browser / script ──HTTPS──►┌──────────────── Fly machine (orchestration only) ────────────────┐
                            │ web (FastAPI)   worker ──spawns──► harbor trial start (1 per run)│
                            │      │            │                     │        │               │
                            │      └──► SQLite ◄┘      tasks/<id>/ ◄──┘        └──► runs/<id>/ │
                            └──────────────────────────────────────────────────────┬───────────┘
                                                                 Daytona API       │
                                                                                   ▼
                          ┌──────── Daytona sandbox (1 per run; all heavy compute) ────────┐
                          │ Claude Code CLI ──► bash, blender -b --python … ──► /app/*.png  │
                          │ then tests/test.sh: grade.py (in Blender) + judge.py           │
                          └─────────────────────────────┬───────────────────────────────────┘
                                                        └──► Anthropic API (agent + judge)
```

**Where things run.** Harbor runs **on the Fly machine**, as a subprocess of the worker: it is the *orchestrator* that talks to Daytona's API (create the sandbox from a snapshot, upload files, exec commands, download `/logs` and `/app`, delete). Everything heavy (the agent, Blender, the grader) runs **inside the Daytona sandbox**. The Fly machine still needs real resources because each harbor process is ~400 MB and CPU-active (§6, §14b).

**Core principle: the database is the only source of truth, and the `runs` table is the queue.** The web process never runs rollouts. It only writes intents (create job, cancel) and reads state. The worker does all execution. Either process can die at any time without losing anything.

### Components

| Component | File | Responsibility |
|---|---|---|
| Config | `app/config.py` | Every setting from env vars. The same image runs locally and on Fly |
| Database | `app/db.py` | Schema; atomic claim; fenced finish; cancel; retry enqueue; job summary |
| Task hosting | `app/tasks.py` | Register task directories by ID; create versions on content change; resolve a run's version; parse timeouts |
| Sandbox cleanup | `app/sandbox.py` | Daytona calls (list/delete) filtered by **our label**, under hard timeouts |
| Worker | `app/worker.py` | Claim loop, harbor subprocesses (live transcript streaming on), heartbeats, cancel, deadline, reaper, orphan sweep, failure classification, retries, per-run token/cost capture |
| Task QA | `app/qa.py` | Per-task evidence bundles (transcripts with screenshots extracted to image files, renders, grader output, task files), the QA procedure, flag validation, report and per-task views |
| Web/API | `app/web.py`, `app/templates/` | Google OAuth, UI pages (environment, jobs, runs with live transcript, QA, sandboxes, dashboard), JSON API, artifact/transcript serving |

---

## 3. Data model

```mermaid
erDiagram
    tasks ||--o{ runs : "task_id"
    tasks ||--o{ task_releases : "versions"
    jobs ||--o{ runs : contains
    runs ||--o| runs : "retry_of"
    qa_reports ||--o{ qa_task_runs : "one per task"
    qa_task_runs }o--|| jobs : "qa_job_id (kind=qa)"
    qa_reports { text id PK
           text job_ids "QA'd jobs (JSON)"
           text task_ids
           text context
           text model }
    qa_task_runs { text qa_id PK
           text task_id PK
           text qa_job_id FK }
    tasks { text task_id PK "directory name, e.g. red-cube"
            int latest_version
            text path "latest version's directory"
            text instruction
            text task_toml }
    task_releases { text task_id PK
            int version PK "1, 2, ..."
            text path "data/tasks/id/vN"
            text content_hash "change detection"
            text task_toml }
    jobs { text id PK
           text created_by
           text agent
           text model
           int n_attempts
           real cancel_requested_at
           text kind "rollout | qa" }
    runs { text id PK
           text job_id FK
           text task_id FK
           int task_version "pinned version"
           int attempt "1..n"
           int try_no "1 = original"
           text retry_of FK
           text status
           text failure_kind "infra|task|timeout"
           text error
           text log_tail
           real reward
           text claim_token "fencing"
           real lease_expires_at
           int cancel_requested
           int manual "1 = manual retry (fresh auto budget)"
           real cost_usd "agent cost from Harbor"
           real not_before "retry backoff"
           text trial_dir "artifact folder" }
```

* **Job status is derived, not stored.** It's computed from its runs (queued / running / cancelling / cancelled / completed), so it can never disagree with them.
* **Summary semantics.** Each (task, attempt) counts once, using its **latest try**. Counts per status (`completed`, `failed:infra`, `failed:task`, `failed:timeout`, `cancelled`, …). **Mean reward** is over graded outcomes: completed runs **and agent timeouts** (graded on what the agent left; 0 if ungraded). Infra/task failures and cancellations have no grade and are excluded. **Pass rate** = attempts with reward 1 ÷ all attempts.

### Where results live

| Data | Location | Why |
|---|---|---|
| Status, reward, failure kind, error, log tail, timing, lineage | **SQLite row** | Small, queryable; powers tables and summaries |
| Transcript (`agent/trajectory.json`), grader `verifier/report.json`, verifier logs, `result.json`, `harbor.log` | **Files** under `data/runs/<run_id>/<task>__<run_id>/` | Large and unstructured. Harbor writes them directly; the row stores the folder path |

---

## 4. Run lifecycle

```mermaid
stateDiagram-v2
    [*] --> queued: job created (tasks × attempts rows, one transaction)
    queued --> running: worker claim (atomic UPDATE, new claim_token + lease)
    queued --> cancelled: cancel (same transaction; never starts)
    running --> completed: harbor result has a reward (even 0)
    running --> failed: infra | task | timeout
    running --> cancelled: cancel seen within ~2s → stop harbor, delete sandbox
    failed --> [*]
    completed --> [*]
    cancelled --> [*]
    failed --> queued: infra & retries left → NEW row (try_no+1, retry_of, backoff)
```


### The worker's two loops (`app/worker.py`)

**Claim loop** (one per worker, `run_forever`): every 2 s, if a slot is free (`MAX_CONCURRENCY`) and ≥ 700 MB memory is free, atomically claim the oldest runnable queued run and start a **watch loop** for it.

**Per-run watch loop** (one per active run, inside `execute`):

```mermaid
flowchart TD
    A([claimed run: status=running, claim_token, lease = now+60s]) --> B[write harbor-config.json<br/>start harbor trial start<br/>own process group, PDEATHSIG]
    B --> C{harbor exited<br/>within 2 s?}
    C -- yes --> F[finalize: read result.json,<br/>classify, write terminal state<br/>WHERE claim_token = mine]
    C -- no --> D{worker shutting down?}
    D -- yes --> S1[reason = shutdown]
    D -- no --> E{past platform deadline?}
    E -- yes --> S2[reason = deadline: Harbor hung]
    E -- no --> H{10 s since last heartbeat?}
    H -- yes --> HB[extend lease<br/>WHERE claim_token = mine]
    HB --> HL{row updated?}
    HL -- no --> S3[reason = lost lease]
    HL -- yes --> R
    H -- no --> R[read cancel_requested, claim_token]
    R --> RT{token still mine?}
    RT -- no --> S3
    RT -- yes --> RC{cancel_requested?}
    RC -- yes --> S4[reason = cancel]
    RC -- no --> C
    S1 --> K[stop harbor: SIGINT, 45 s grace,<br/>then SIGKILL]
    S2 --> K
    S3 --> K
    S4 --> K
    K --> X[delete sandbox by run_id label<br/>safety net, idempotent]
    F --> X2[delete sandbox by run_id label<br/>safety net, idempotent]
    X --> L{reason}
    L -- lost lease --> N([write nothing:<br/>the reaper owns the run now])
    L -- cancel --> CN([status = cancelled])
    L -- shutdown --> SH([failed: infra, requeued at once,<br/>no retry budget used])
    L -- deadline --> DL([failed: infra, auto-retry])
    X2 --> DONE([completed / failed])
```

### Sequence: one run, happy path

```mermaid
sequenceDiagram
    participant UI as Web/API
    participant DB as SQLite
    participant W as Worker
    participant H as harbor trial start
    participant D as Daytona
    UI->>DB: INSERT job + runs (queued)
    loop every 2s while a slot is free
      W->>DB: claim oldest queued run (status=running, claim_token, lease=now+60s)
    end
    W->>H: spawn with harbor-config.json (labels, auto_snapshot, ttl)
    H->>D: create sandbox from snapshot (label app/run_id/claim)
    H->>D: install agent, run agent (instruction.md)
    H->>D: upload tests/, run test.sh → reward.txt
    H->>D: download /logs → data/runs/<id>/…, delete sandbox
    par while harbor runs
      W->>DB: every 2s check cancel_requested, every 10s renew lease (fenced)
    end
    H-->>W: exit
    W->>D: delete any sandbox labeled run_id (idempotent safety net)
    W->>DB: fenced UPDATE … WHERE claim_token=mine → completed, reward
    UI->>DB: job page polls (auto-refresh 5s)
```

---

## 5. Task hosting

* **ID** = the task's directory name (`red-cube`), stable and human readable. Task source directories ship in the image at `/srv/tasks/<task_id>/` (copied from `starter/tasks`).
* **Versions are sequential (`v1`, `v2`, …) and created automatically.** At startup each source directory is compared with its latest stored version: first a cheap fingerprint (paths, sizes, mtimes); only if that differs, a content hash. If the contents changed, they're stored as the next version; touching files without changing them creates nothing. The hash is only for change detection: versions are labelled by number.
* **Each version is stored once**, as an immutable copy at `data/tasks/<task_id>/v<n>/`, with a `task_releases` row (instruction, task.toml, path). `tasks.latest_version` points at the newest.
* **Jobs default to the latest version**; an older one can be picked per task (job form: a version selector appears only for tasks with more than one version; API: `"task_versions": {"knife-board": 1}`). Every run records its `task_version` (retries keep it), and the worker runs Harbor on that version's copy, so results always say which task files produced them.
* Jobs reference tasks by ID: each run's `task_id` is a **foreign key** to `tasks`; job creation validates every ID and version up front and rolls back the whole job if one is unknown.
* **Task QA** reviews the task files of the version the runs used.
* **Daytona images:** Harbor's auto-snapshot is keyed on the `environment/` folder's contents, so a version with a changed Dockerfile or assets automatically gets its own image. Caveat: a snapshot's CPU/memory are fixed when first built, so a version that changes only `memory_mb` in task.toml reuses the old image's resources until the snapshot is rebuilt (§14).

---

## 6. Concurrency

* `MAX_CONCURRENCY` (env var) caps simultaneous runs per worker. The claim loop only claims when `len(active) < MAX_CONCURRENCY`.
* Each run is its **own OS process** (`harbor trial start`) watched by its own asyncio task. A hung Daytona call or hung Harbor process stalls only that run, never the claim loop or other runs.
* Every direct Daytona call (cleanup) runs in a thread under `asyncio.wait_for` with a hard timeout.
* **Admission control.** The worker claims at most one new run per 2 s tick (harbor start-ups are CPU-heavy: several CPU-seconds of imports each), and only if `MemAvailable` ≥ `MIN_FREE_MEMORY_MB` (700). It never starts a harbor process that won't fit.
* **Sizing (measured in production).** Each `harbor trial start` process is ~**400 MB RSS** and consumes real CPU while it polls/streams. On Fly `shared-cpu-2x` / 4 GB we run `MAX_CONCURRENCY=2`. Memory alone would allow ~6, but shared vCPUs have a small guaranteed baseline plus burst credit, and 6 concurrent harbors exhausted the credit (see §14 incidents). Dedicated CPUs (`performance-2x`) support ~6.
* Total parallelism is bounded by the number of workers × `MAX_CONCURRENCY`. Daytona org quotas and Anthropic rate limits are the real external limits (see §12).

---

## 7. Crash safety: "a restart neither loses nor duplicates runs"

Three mechanisms:

1. **Durable queue.** Runs are rows, not in-memory items. Nothing exists only inside a process.
2. **Leases.** A claim sets `lease_expires_at = now + 60s`. The owner renews it every 10 s. An expired lease means the owner is presumed dead.
3. **Fencing tokens.** Each claim writes a fresh random `claim_token`. **Every** worker write about a run is `WHERE id=? AND claim_token=? AND status='running'`. A worker that lost its lease (slow, not dead) can't overwrite anything, so a run is never finished twice.

| Scenario | What happens | Result |
|---|---|---|
| **Worker killed hard** (`kill -9`, OOM, machine dies) | On Linux its harbor children die too (`PR_SET_PDEATHSIG`). Leases stop being renewed. Any worker's **reaper** (every 15 s) finds expired leases → deletes that run's sandbox **by label** → marks it `failed: infra – worker lost` → enqueues a linked retry (backoff). | Not lost (retried), not duplicated (old process dead and fenced out), original failure kept |
| **Graceful stop / deploy** (SIGTERM/SIGINT) | Stop claiming → SIGINT each harbor (lets it clean up) → delete sandboxes → mark `failed: infra – worker shut down` → **immediate** linked retry (delay 0) | Recovers without waiting for lease expiry |
| **Worker slow, lease taken over** | Its heartbeat/claim-token check returns "not mine" → it kills its harbor process and writes nothing | No double write |
| **Web process restarts** | Holds no run state. Users just reload | Nothing to recover |
| **Crash between "harbor exited" and "sandbox deleted"** | **Orphan sweep** (every 2 min) deletes our sandboxes whose run is in our DB and no longer `running`. Sandboxes with an unknown `run_id` are skipped (left to the TTL), so a second deployment can never destroy another's live runs. Each deployment uses its own label (`nate-rollout-platform` in prod, `…-local` in dev) | No leaked sandboxes, no cross-deployment deletes |
| **Everything is dead** | Every sandbox is created with a Daytona-side **TTL (150 min)** that Harbor keeps renewing while alive. With no renewals, Daytona deletes it itself | Final backstop |
| **Two workers claim at once** | Claim is `BEGIN IMMEDIATE` + `UPDATE … WHERE status='queued'`, a single writer in SQLite | Exactly one wins |

**Verified locally (2026-12-01):** submitted an oracle job, `kill -9` the worker and its harbor process mid-run, started a fresh worker. The reaper marked try 1 `failed: infra – worker lost` after the lease expired, enqueued try 2 (`retry_of` = try 1) with a 30 s backoff, and try 2 completed with reward 1.0. The job summary counted 1 attempt (2 rows) with mean reward 1.0.

---

## 8. Cancellation

* `POST /api/jobs/{id}/cancel` (and the UI button). **Idempotent**: `cancel_requested_at = COALESCE(existing, now)`.
* **Queued runs** become `cancelled` in the *same transaction*, so a worker can never claim them afterwards.
* **Running runs** get `cancel_requested=1`. The owning worker checks every ~2 s, then: SIGINT harbor (45 s grace for its own cleanup and log download) → SIGKILL if needed → **delete the sandbox by label** (we don't trust Harbor alone) → `cancelled` (not failed), keeping whatever artifacts were downloaded.
* **Cancel while the worker is down or restarting:** the flag is in the DB. When the lease expires, the reaper sees `cancel_requested` → deletes the sandbox → `cancelled`. No retry is enqueued for a cancelled job.


### Cancel workflow

```mermaid
sequenceDiagram
    participant U as User / API client
    participant W as Web process
    participant DB as SQLite
    participant K as Worker (watch loop)
    participant H as harbor process
    participant D as Daytona
    U->>W: POST /jobs/{id}/cancel
    W->>DB: BEGIN IMMEDIATE (write lock)
    W->>DB: jobs.cancel_requested_at = COALESCE(existing, now)
    W->>DB: queued runs -> status cancelled (can never be claimed)
    W->>DB: running runs -> cancel_requested = 1
    W->>DB: COMMIT
    W-->>U: 303 back to job page (or JSON)
    loop every ~2 s per running run
        K->>DB: read cancel_requested, claim_token
    end
    K->>H: SIGINT to process group
    H->>D: download /logs (partial transcript), delete sandbox
    Note over K,H: SIGKILL if harbor is still running after 45 s
    K->>D: delete any sandbox labeled run_id (safety net)
    K->>DB: UPDATE run -> cancelled WHERE claim_token = mine
    Note over K,DB: no retry for cancelled runs
    alt the owning worker is dead
        K->>DB: reaper: lease expired and cancel_requested = 1
        K->>D: delete sandbox by run_id label
        K->>DB: run -> cancelled (not failed), no retry
    end
```

Measured in production: the worker noticed the flag in about 1 s; runs were `cancelled` and their sandboxes gone from Daytona about 25 s after the request (mostly Harbor's cleanup and Daytona's delete).


---

## 9. Failure classification and retries

**How we know:** when a rollout fails, Harbor writes the name of the exception that stopped it into `result.json` (`exception_info.exception_type`, e.g. `SandboxBuildFailedError`). `classify()` in `app/worker.py` looks that name up in three lists. A few failures we detect ourselves because Harbor never got to write anything (worker lost, Harbor crashed, Harbor hung). The test behind each category: *"if I rerun this exact rollout, does the outcome tell me anything new?"*

| Kind | Meaning | Errors (how we detect them) | Retried? |
|---|---|---|---|
| **task** | The task itself is broken or under-provisioned: it fails the same way every time until someone fixes the task | `SandboxBuildFailedError` (the task's Docker image won't build) · `RewardFileNotFoundError` / `RewardFileEmptyError` (the grader produced no reward) · `AddTestsDirError` · `MemoryLimitExceededError`, `SandboxLikelyOutOfMemoryError`, or **exit code 137** in the message (killed for memory) · `VerifierTimeoutError` (grader too slow for its own limit) · `ImageMirrorError` | **No**, fix the task |
| **infra** (transient) | Our / Harbor's / Daytona's / the API's machinery failed; likely to work next time | Detected by us: worker lost (lease expired), worker shut down (deploy), Harbor exited **without `result.json`** (crash), Harbor hung past the platform deadline. From Harbor: `EnvironmentStartTimeoutError`, `AgentSetupTimeoutError`, `SandboxTransportError`, API overloaded / rate-limited / 5xx / connection errors. **Any unrecognised exception** | **Yes, automatically**: 2 per chain, 30 s then 60 s backoff (deploy interruptions don't use the budget) |
| **infra** (configuration) | Our setup is wrong; retrying fails identically until a human fixes it | `ApiKeyRejectedError` · `MissingModelCredentialError` · `ModelNotFoundError` · `AgentAuthenticationError` · `ApiUsageLimitError` (quota) · `MissingExtraError` | **No**, fix the config |
| **timeout** | The **agent** ran out of time: a result about the model | `AgentTimeoutError`. Harbor still grades what the agent left; that grade is recorded and counts in the mean (0 if none) | No |
| *(not a failure)* | Finished and graded | reward 0.0–1.0 | No |

**Caveats:** the lists are a judgment (Harbor doesn't label errors retryable). Unknown errors default to retryable infra because transient is more likely and the cap bounds the cost of being wrong. Some errors are ambiguous: `NonZeroAgentExitCodeError` is `task` only with exit 137, otherwise retryable infra; a sandbox that silently hangs mid-agent-phase looks like `AgentTimeoutError` (liveness probe not built, §14). The rules improve with evidence: the exit-137 rule came from a real production failure being retried pointlessly.

* **Only automatic retries are capped; manual retries never are.** Rules for automatic retries, counted per **chain** (a chain starts at the original run, or at a manual retry):
  * at most `MAX_AUTO_RETRIES=2` retries for infra failures the run suffered (worker lost, harbor crash, API errors);
  * interruptions *we* cause (deploy / graceful shutdown) are requeued immediately without using that budget;
  * a loop guard of `MAX_TOTAL_TRIES=6` automatic tries per chain, of any cause, so repeated restarts can never requeue (and re-bill) a run forever.
* **Manual retry** (`POST /runs/{id}/retry`, button on job and run pages): allowed for the latest try of any finished run (completed, failed or cancelled), creates a new linked row marked `manual`, and **starts a fresh automatic budget**. A user who retries an attempt that already used its 2 automatic retries still gets automatic retries on the new chain. Double-clicks get 409 (the original is no longer the latest try). Retrying inside a cancelled job re-activates the job.
* Cancel is **per job** (spec 2.3); there is no per-run cancel.
* The finish write and the retry insert happen in **one transaction**, so a crash between them can't drop the retry.
* **Exit code 137** (SIGKILL inside the sandbox, typically the memory limit) is classified `task` and not retried, with the hint "likely out of memory; check the task's memory_mb". Found in production: the dynamic-water oracle was being retried pointlessly.
* Every failed run stores `error` (exception type and message) and `log_tail` (traceback + end of harbor.log), shown on the run page. The reason is visible in the UI, not just in server logs.
* When the agent times out but the verifier still ran, the reward is kept alongside `failed: timeout`. Example: the dynamic-water oracle under local emulation hit `AgentTimeoutError` at 3600 s and still scored 0.8.

---

## 10. Timeouts and deadlines

| Layer | Source | Enforced by |
|---|---|---|
| Build / agent / verifier timeouts | `task.toml` (e.g. red-cube: 1200 / 900 / 600 s) | **Harbor** (→ `*TimeoutError` → `failed: timeout`) |
| **Platform deadline** = build + agent + verifier + slack (900 s) | computed per run from the task's `task.toml` | **Worker**. Kills harbor if Harbor itself hangs (stuck API call, deadlock). Classified **infra** and retried, since Harbor enforces every task timeout itself, so reaching this means something hung |
| Daytona API calls (cleanup) | `DAYTONA_CALL_TIMEOUT_SEC=60` | `asyncio.wait_for` |
| Sandbox lifetime | `SANDBOX_TTL_MINUTES=150` | **Daytona** (backstop) |

The slack covers phases Harbor doesn't time from `task.toml`: sandbox creation, agent install (~2 min for Claude Code), test upload, artifact download, deletion. The deadline is a backstop, so it's generous on purpose. Killing a legitimate run is worse than holding a slot a little longer.

---

## 11. Security

* **Auth:** Google OAuth (OIDC). Access requires `email_verified` **and** (domain ∈ `ALLOWED_EMAIL_DOMAINS`=`ambitus.ai` **or** email ∈ `ALLOWED_EMAILS`=`natekimball1@gmail.com`). Checked again on every request against the signed session cookie.
* **API:** the same session, or `Authorization: Bearer <token>` (`API_TOKENS` secret) for scripts.
* **Shared Daytona org:** the org holds ~130 sandboxes from other systems (Ambitus production). We label every sandbox `app=nate-rollout-platform` and **every list/delete query filters on that label server-side** (plus a client-side recheck). The platform can't see or delete anything it didn't create.
* **Agent isolation:** Harbor uploads `tests/` and `solution/` only *after* the agent finishes, so the agent can't read the rubric.
* **Artifacts:** file serving resolves paths and rejects anything outside the run's folder (path traversal tested: `../` and `%2e%2e` → 404). Agent session/credential files (`agent/sessions/`) aren't listed.
* **Secrets:** API keys live in Fly secrets / local `.env` files, all gitignored. Never in code or the image.

---

## 12. Trade-offs and alternatives considered

| Decision | Chosen | Alternative | Why |
|---|---|---|---|
| Queue | DB table + polling (2 s) | Redis/SQS/Celery, Postgres LISTEN/NOTIFY | The queue *is* the durable state, so there's nothing to keep in sync. Polling cost is trivial; push saves ~2 s on multi-minute runs |
| Database | SQLite (WAL) on a volume | Postgres | One machine, one disk → no extra service. Limit: can't add worker *machines*. Queue logic ports directly (`FOR UPDATE SKIP LOCKED`) |
| Artifacts | Local volume | S3 / Tigris / GCS | Harbor writes files locally anyway, and one machine reads them. Move to object storage when there are multiple machines |
| Execution unit | One `harbor trial start` per run | One `harbor run` per job | Per-run cancel, retry, crash recovery and concurrency control. Harbor has no per-trial cancel, and `job resume` needs the job dir on the same disk |
| Build our own vs `harbor serve` | Our own queue | `harbor serve` (Harbor 0.27 includes a server with a persistent queue) | The assignment evaluates exactly these semantics (leases, fencing, cancel, linked retries, failure classes). Worth reading for comparison |
| Image builds | Harbor `auto_snapshot` (snapshot per environment content) | Build the Dockerfile every run (~4 min), or a prebuilt registry image | First run of an environment pays the build; later runs start in seconds |
| Processes | web + worker as separate processes | Worker as a background task in the web server | You can kill or restart the worker independently (demo + isolation); a web crash can't kill runs |
| Hosting | Fly.io | GCP Cloud Run + Cloud SQL; Vercel | Fly runs long-lived processes with a volume in a few commands. Vercel functions can't host multi-minute workers. GCP is fine but more setup |
| UI | Server-rendered Jinja + meta refresh | React SPA + websockets | Not required to be pretty. Zero build step. Live updates via 5 s auto-refresh |
| Retry linkage | New row per try | Mutate the row in place | Spec: the original failure must survive and retries must be linked |

---

## 13. Scaling plan

**Stage 0 (today):** 1 machine, SQLite, local volume, `MAX_CONCURRENCY` ≈ 4–16. The worker is mostly I/O-wait (sandboxes do the compute), so one small VM can supervise dozens of runs.

**Stage 1: multiple workers, many runs**
* **SQLite → Postgres** (managed). Claim becomes `SELECT … FOR UPDATE SKIP LOCKED LIMIT n`. Leases, fencing, the reaper and retries are unchanged.
* **Local artifacts → object storage** (S3 / Tigris / GCS). After harbor exits the worker uploads `trial_dir` to `s3://bucket/runs/<run_id>/…`; the DB stores the prefix; the UI serves pre-signed URLs. Task directories go to `s3://bucket/tasks/<id>/<release>.tar.zst`, cached on worker disk.
* Web and workers become separate, stateless, horizontally scaled services. Autoscale workers on queue depth.

**Stage 2: fleet concerns**
* **Rate limiting / fairness:** per-model and per-user concurrency caps (Anthropic rate limits), Daytona quota awareness, priority queues.
* **Streaming:** built today as Harbor's 2-second SSH sync + a 5-second page refresh (§P3); at scale push updates to the browser (server-sent events) and store progress incrementally in object storage.
* **Snapshots management:** pre-warm snapshots when a task is added, instead of on the first run; garbage-collect old ones.
* **Cost & duration dashboard:** built (§P3) from Harbor's per-run agent cost; at scale also meter the LLM judge and Daytona sandbox-minutes, and add budgets/alerts per user or model.
* **Task releases and named sets:** frozen task releases (`red-cube@v1`) and named sets of them ("blender-v1") for reproducible benchmark jobs.
* **Observability:** structured logs, metrics (queue depth, run latency by phase, failure rate by kind), alerting on reaper activity spikes.

---

## 14. Known limitations / honest caveats

* **macOS dev:** `PDEATHSIG` is Linux-only, so locally a hard-killed worker can leave its harbor child running (production on Fly is Linux). The crash test locally killed harbor manually to simulate it.
* **Partial artifacts on cancel** depend on what Harbor downloads during its SIGINT cleanup. An improvement is for the worker to download `/logs` from the sandbox itself before deleting it.
* **Judge nondeterminism:** visual criteria are LLM-judged (up to 71% of reward weight for coffee-mug). The same output can score differently between runs. Programmatic checks are the stable signal.
* **Shared snapshots:** `auto_snapshot` names are content hashes in the shared Daytona org, so an identical environment built by anyone is reused (a benefit, but not isolated).
* **Judge cost not tracked:** the dashboard shows the agent's LLM cost from Harbor; the grader's LLM-judge calls and Daytona sandbox time aren't metered.
* **QA agent reliability:** the QA agent's findings were accurate in every production run (verified against the code), but it doesn't always follow the procedure's severity/comparison rules, and LLM output varies between runs. Improvement: compute objective anomalies in code and emit them as deterministic flags; measure the QA agent against a QA eval set of tasks with planted, known problems.
* **Hung sandbox vs agent timeout:** Harbor wraps the whole agent phase in one timer, so a sandbox that stops responding mid-command surfaces as `AgentTimeoutError`, same as a slow agent. Fix (not built): a periodic liveness probe (`true` via the Daytona API, by run label) during the agent phase; a timeout with failing probes becomes `infra: sandbox unresponsive`.
* **Single machine:** the volume ties web and worker to one Fly machine (see §13).
* **Graceful shutdown budget:** Fly's `kill_timeout` must be long enough for harbor SIGINT cleanup, or the worker falls back to lease-expiry recovery (still correct, just slower).

---

## 14b. Production incidents (2026-12-01) and what they taught us

| # | Symptom | Root cause (evidence) | Fix |
|---|---|---|---|
| 1 | Create-job form → 500 | `sqlite3` "objects created in a thread can only be used in that same thread": FastAPI opened the request's connection in a threadpool thread and used it on the event-loop thread (async handler) | `check_same_thread=False`; each connection is still owned by exactly one request |
| 2 | Local dev and prod could delete each other's sandboxes | Both used the same Daytona label; the orphan sweep deleted "ours" whose run it didn't recognize | Per-deployment label (`…-local` for dev) **and** the sweep only deletes sandboxes whose run is in *its own* DB and not running; unknown → skipped (TTL handles it) |
| 3 | Harbor killed, then the whole VM died | Kernel log: `Out of memory: Killed process (harbor)`; 6 × ~400 MB harbor on 2 GB | 4 GB VM + memory admission control |
| 4 | Health checks failing for minutes; Harbor taking 3+ min to start | **93% CPU steal**, CPU PSI ~75% (measured via `/proc/stat`, `/proc/pressure/cpu`): shared-CPU burst credit exhausted by 6 harbors + re-hashing 330 MB of tasks on every boot | Hash cache (boot import 0.01 s; healthy 6 s after start), background import, staggered claims, `MAX_CONCURRENCY=2` on shared CPU |
| 5 | Machine stopped every ~5 min (`requested_stop=true`, `oom_killed=false`) | Fly **trial account** limit: machines stop ~5 min after start (events at 20:01:05 → 20:06:05, 20:18:26 → 20:23:39) | Added a card to the Fly account |
| 6 | Runs requeued again and again during #5 | Shutdowns (correctly) didn't use up the retry budget, so nothing stopped the loop | `MAX_TOTAL_TRIES=6` loop guard on automatic tries per chain |
| 7 | Cancel said "sandbox destroyed" when none existed | Message hard-coded | Message now reports what happened: destroyed by platform / Harbor cleaned up / Harbor hadn't created one yet |

**What held up throughout:** no run was ever lost or double-finished. Every interruption (manual `kill -9`, OOM, VM crash, 4 machine stops) left a `failed: infra` record with a linked retry. A real `kill -9` of the worker in production showed all 6 harbor children dying within 1.5 s (PDEATHSIG) and the worker restarting immediately.

---

## 15. API

The spec's exact paths work (`POST /jobs`, `GET /jobs/{id}`, `GET /runs/{id}`, `GET /runs/{id}/transcript`, `POST /jobs/{id}/cancel`): they return JSON to API clients (bearer token or `Accept: application/json`) and the HTML page to browsers. The same endpoints also exist under `/api/...`:

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/tasks?environment=blender` | List tasks |
| GET | `/api/tasks/{task_id}` | Task detail (instruction, task.toml) |
| POST | `/api/jobs` | `{"task_ids": [...], "model": "anthropic/claude-sonnet-5-5" \| "oracle", "n_attempts": 1-10, "task_versions": {"knife-board": 1}}` → job with runs (`task_versions` optional; default latest) |
| GET | `/api/jobs`, `/api/jobs/{id}` | Job + derived status + counts + per-run rows |
| POST | `/api/jobs/{id}/cancel` | Idempotent cancel |
| POST | `/qa` | Start Task QA across jobs: `{"job_ids": [...], "task_ids": [...], "context": "optional focus", "model": "..."}` → QA report (tasks must have all runs finished in those jobs) |
| POST | `/jobs/{id}/qa` | Same, for one job (`job_ids` taken from the path) |
| GET | `/qa`, `/qa/{id}` | Per-task QA results across all reports; one report with its flags |
| POST | `/runs/{id}/retry` (also `/api/...`) | Manual retry of a terminal run (new linked row; never capped; starts a fresh automatic-retry budget; 409 if not the latest try or not finished) |
| GET | `/api/runs/{id}` | Run detail, error, log tail, grader report, artifact list |
| GET | `/runs/{id}/transcript` (also `/api/...`) | ATIF trajectory JSON (or raw agent log for oracle); **live** while the run is in progress |
| GET | `/runs/{id}/files/{path}` | Any artifact of a run (render, logs, report); bearer token or session |
| GET | `/qa/new?job_ids=…` | Form for QA across the selected jobs (reached from the Jobs page) |
| GET | `/sandboxes` (JSON at `/api/sandboxes`) | Live Daytona sandboxes with our label, joined to their runs (ground truth from the Daytona API) |
| GET | `/dashboard` | Duration and cost: totals, by model, by task, by job (JSON with a bearer token) |

```bash
curl -X POST $URL/api/jobs -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"task_ids":["red-cube","knife-board","mushroom-cluster"],"model":"anthropic/claude-sonnet-5-5","n_attempts":2}'
```

---

## 16. Questions we expect, with short answers

**Q: What happens if the worker is killed in the middle of a job?**
Its runs keep `status=running` with leases that stop being renewed. Within ~60 s (lease) + ≤15 s (reaper interval), any worker reaps them: deletes their sandboxes by label, records `failed: infra – worker lost`, and enqueues linked retries. Queued runs are unaffected and are picked up by the next worker. The harbor children die with the worker (PDEATHSIG), and fencing tokens stop a zombie from writing results.

**Q: How do you guarantee no duplicates?**
Atomic claim (single writer + `WHERE status='queued'`), fenced writes (`claim_token`), and the old process is killed (PDEATHSIG / lease-loss self-kill). A retry is a new, explicit row, not a silent duplicate.

**Q: What if Daytona hangs?**
Harbor has per-phase timeouts. If Harbor itself hangs, the platform deadline kills it. Direct Daytona calls have hard timeouts. Every run is isolated in its own process, so one bad sandbox never blocks the queue.

**Q: How do you make sure sandboxes are cleaned up?**
Four layers: Harbor deletes on completion → the worker deletes by `run_id` label after every run → the orphan sweep deletes our sandboxes whose run isn't running → the Daytona TTL deletes anything not renewed.

**Q: The Daytona account is shared. How do you avoid deleting someone else's sandbox?**
Every query filters server-side on `app=nate-rollout-platform` (and is rechecked client-side). We can't see anything else.

**Q: Why SQLite?**
One machine and a single writer → simplest correct option. WAL lets web and worker run concurrently. The migration path to Postgres is mechanical (§13).

**Q: Why poll instead of push?**
Durability comes for free, there's no extra infrastructure, and 2 s latency doesn't matter for runs lasting minutes.

**Q: Why one Harbor invocation per run?**
Per-run cancel, retry, recovery and concurrency control. Harbor's job-level features (retries, resume) can't target individual runs or survive the machine disappearing.

**Q: How are tasks hosted?**
Task directories ship in the image and are addressed by ID (directory name). Versions `v1`, `v2`, … are created automatically when a task's contents change, each stored once as an immutable copy. Jobs default to the latest version and can pin older ones; every run records its version, so old results stay reproducible and explainable (§5).

**Q: How do retries work? Is there a cap?**
Only automatic retries are capped: infra failures get up to 2 automatic retries (30 s, 60 s backoff); task failures, timeouts and reward 0 are never auto-retried. Deploy interruptions are requeued without using the budget, with a loop guard of 6 automatic tries. Manual retries are never capped and each starts a fresh automatic budget. Every retry is a new row linked by `retry_of`, so the original failure record survives.

**Q: What's a task failure vs an infra failure vs a timeout?**
Ask "if I rerun this exact rollout, do I learn anything new?" **Infra**: yes, it was bad luck in our/Harbor's/Daytona's/the API's infrastructure (sandbox creation, Harbor crash, sync-back, worker lost, setup timeouts, Harbor hung) → retried automatically. **Task**: no, the task itself is broken or under-provisioned (image build, grader broken or too slow, out of memory) → fix the task. **Timeout**: no, the *agent* ran out of time; that's a result about the model, so the rollout is graded on what it left behind (spec: "let it work until it stops or times out, run the grader, record the reward"). Known limitation: a sandbox that silently hangs mid-agent-phase looks like an agent timeout in Harbor's output; distinguishing it would need a liveness probe during the run (designed, not built).

**Q: How do you tell an infra failure from a task failure from a timeout?**
Harbor's `exception_type` is mapped to a kind (§9). No `result.json` = harbor crashed = infra. Reward 0 is a result, not a failure.

**Q: How does cancel work while a worker is restarting?**
The cancel intent is a DB flag. Queued runs are cancelled immediately. For running runs, either the live owner sees the flag within ~2 s, or the reaper sees it after lease expiry. Either way the sandbox is destroyed and the run ends `cancelled`. Repeated calls change nothing.

**Q: Why is concurrency only 2 in production?**
It's sized to the hardware, not the design. Each harbor process is ~400 MB and uses real CPU; on a shared-CPU Fly VM we measured 93% CPU steal at 6 concurrent runs. It's one env var (`MAX_CONCURRENCY`) plus admission control; dedicated CPUs handle ~6 per machine, and more machines scale it linearly once the DB is Postgres (§13). A lighter design would call Harbor's Python API inside the worker instead of spawning a 400 MB process per run, trading away per-run process isolation.

**Q: What went wrong when you deployed, and how did you debug it?**
See §14b: OOM (kernel log), CPU starvation (steal time and PSI from `/proc`), trial-account stops (Fly machine event log showing 5-minute start→stop pairs). Each was diagnosed from evidence, not guesswork, and the recovery design kept every run accounted for throughout.

**Q: Can I watch a run while it's in progress?**
Yes. Harbor's streaming re-downloads the agent's transcript from the sandbox every 2 s over SSH; the run page shows it plus the Harbor log, refreshing every 5 s (§P3).

**Q: How does Task QA work?**
Pick finished jobs (e.g. an oracle job plus model jobs) and tasks. Each task gets its own QA run: a generated Harbor task whose sandbox holds every rollout of that task (transcripts with pointers to the screenshots the agents saw, renders, grader reports, rewards) plus the task's own files. A Claude Code agent views all the images, reviews the rollouts and the rubric against the instruction (6 categories), and returns flags with evidence and a fix (§P2.4).

**Q: How would you scale to 10,000 concurrent rollouts?**
Postgres + `SKIP LOCKED`, S3 for artifacts and bundles, stateless autoscaled workers, per-model/per-user rate limiting, pre-warmed snapshots, and Daytona quota management (§13).

**Q: What does the oracle prove?**
That the environment builds and the grader can award full marks. With the judge off, all 6 oracles scored 1.0 programmatically (except dynamic-water under local emulation, which timed out rendering). With the judge on, several goldens score < 1 because they don't fully satisfy their own prompts, a task-quality issue for QA.

**Q: What does `tests/test.sh` do?**
Identical for all tasks: `grade.py` (inside Blender) opens the agent's `.blend` and runs the programmatic checks in `checks.py` named by `rubric.json`; `judge.py` sends the render/frames + visual criteria to the LLM judge; reward = passed weight / evaluated weight (0 if a deliverable is missing), written to `/logs/verifier/reward.txt`.

---

## 17. Verified results so far

| Check | Result |
|---|---|
| Oracle, judge off, local Docker: red-cube, coffee-mug, knife-board, microwave, mushroom-cluster | 1.0 each |
| Oracle dynamic-water, local (emulated amd64) | 0.8, `AgentTimeoutError` at 3600 s (render too slow under emulation) |
| Oracle red-cube on **Daytona** via `harbor trial start` + our labels + auto_snapshot | 1.0 in 18 s; sandbox deleted |
| Claude Sonnet 5.5 (claude-code) red-cube, local | 0.8 (4/4 programmatic; judge: cube renders nearly white), $0.026, 3m41s |
| Platform end-to-end (API → worker → harbor → result), local Docker | `completed`, reward 1.0 |
| Crash test (kill -9 worker + harbor mid-run) | try 1 `failed: infra – worker lost` → linked try 2 `completed` 1.0 |
| Auth | unauthenticated UI → login; API → 401; non-allowed email rejected |
| Path traversal on artifact route | 404 |

### Production verification (2026-12-01, Fly shared-cpu-2x / 4 GB, concurrency 2, Daytona)
| Test | Job | Result |
|---|---|---|
| 1. Clean 3 × 2 Sonnet 5.5 (red-cube, knife-board, mushroom-cluster) | `6590c3b96ea0` | 6/6 `completed` on first try; rewards 1.0/1.0, 0.69/0.92, 0.78/0.52; mean 0.82; machine stayed up throughout; 0 sandboxes left |
| 2. `kill -9` worker with 2 live sandboxes (red-cube × 2) | `68cd9096aad9` | Harbor children died in < 1.5 s (PDEATHSIG); worker restarted; 66 s later both runs `failed: infra – worker lost`, sandboxes `DESTROYING`, linked try 2s queued; both completed (0.8, 1.0) with renders; 0 sandboxes left |
| 3. Cancel with 2 live sandboxes (knife-board × 2), agents 45 s in | `dd9d7120feee` | `cancelled` in 25 s; 0 sandboxes on Daytona; partial transcripts kept (prompt + 2 tool calls); 2nd cancel = no-op |
| 4. dynamic-water oracle on Daytona | `be7d5391b5e0` | Blender SIGKILLed after 2 frames (exit 137) on 3 tries → task issue; exposed a classification bug (was `infra` + retried), fixed |
| 4b. Same oracle with an 8 GB sandbox (Harbor direct, no snapshot) | `dw-oracle-8g-nosnap` | 250/250 frames, 6/6 programmatic checks pass; judge 1/3 visual → reward 0.625; agent phase took 54 of 60 min. Confirms memory was the cause |
| Automated suite | `uv run pytest` | **72 tests, all passing:** claim races, fencing, every worker path with a fake harbor, reaper, retries/caps (incl. fresh budget per manual-retry chain), job cancel, timeout reclassification, task registration and versions, schema migrations (incl. a real legacy DB), Task QA (eligibility, per-task bundles, screenshot extraction, required images, end-to-end through the worker, page rendering), live transcript, dashboard, sandboxes page, auth, path traversal, spec paths |

## 18. Demo script

1. **Open the URL** → Google login → environment page lists the 6 tasks by ID.
2. **Create a job:** 3 tasks, Sonnet 5.5, 2 attempts → job page shows "3 tasks × 2 attempts = 6 runs"; watch them go queued → running → completed (auto-refresh). Open **Sandboxes** in another tab (or the Daytona dashboard filtered by `app=nate-rollout-platform`) to watch sandboxes appear and disappear.
3. **Watch a run live:** open a running run → the live transcript and Harbor log update every few seconds.
4. **Open a finished run** → reward, per-criterion grader report, the render the grader saw, and the full transcript with the screenshots the agent looked at.
5. **Kill the worker** mid-job: `fly ssh console -C "pkill -9 -f app.worker"` → Harbor children die with it, the worker restarts within seconds, and ~60–75 s later the interrupted runs show `failed: infra – worker lost` with linked retries that then complete; their sandboxes disappear.
6. **Cancel** another job mid-flight → queued runs `cancelled` instantly, running runs within seconds, sandboxes gone; cancel again → no change.
7. **Retry** a finished run manually → new linked try on the same attempt.
8. **Task QA:** on Jobs, tick an oracle job + model jobs → **QA selected jobs** → one QA run per task in parallel → flags with evidence and fixes on the report and `/qa`.
9. **Dashboard:** duration and cost by model, task and job.
