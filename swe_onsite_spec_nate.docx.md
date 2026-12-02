# On-site Project: Build a Hosted RL Rollout Platform

Welcome\! 

Today you'll build a small but real piece of infrastructure: a hosted platform that takes RL task definitions, runs AI agents against them in remote sandboxes, and scores the results. 

You can use any language, framework, or tooling you like, including AI coding assistants. We're interested in your judgment and the system you ship.

## Background and context

### What an RL environment is

When we train models with reinforcement learning, we need places for the model to *act* and a way to *score* what it did. 

An **environment** is a sandboxed world — typically a docker container image with some software installed — where an agent can run commands, edit files, and otherwise do work. 

The same environment is often reused across many tasks.

### What a task is

A **task** is one concrete problem posed inside an environment. It consists of:

* the **environment** it runs in;

* an **instruction** — the prompt given to the agent ("fix the failing test in src/parser.py", "add a CLI flag that…");

* a **grader** — a script that inspects the sandbox after the agent finishes and produces a **reward** (usually a number in \[0, 1\]);

* optionally a **reference solution** (an "oracle") that is known to achieve full reward, useful for verifying the grader itself works.

### What a rollout is

A **rollout** (or **run**) is one attempt by an agent at one task: spin up a fresh sandbox from the environment, hand the agent the instruction, let it work until it stops or times out, run the grader, record the reward and the full **transcript** (every message, tool call, and result). 

A **job** is a batch of rollouts — some set of tasks, each attempted some number of times.

### Harbor

**Harbor** is the open-source framework and task format we standardize on. It defines how a task is laid out on disk and provides a CLI (harbor run) that executes an agent against a task in a sandbox and writes out the transcript, grader output, and reward.

* Website and docs: [https\://harborframework.com](https://harborframework.com)

* Source: [https\://github.com/laude-institute/harbor](https://github.com/laude-institute/harbor)

* Task format reference: [https\://harborframework.com/docs/tasks](https://harborframework.com/docs/tasks)

A Harbor task directory looks like:

my-task/  
├── task.toml          \# metadata, timeouts, resource hints  
├── instruction.md     \# prompt given to the agent  
├── environment/       \# Dockerfile — the sandbox the agent works in  
├── solution/solve.sh  \# reference (oracle) solution  
└── tests/test.sh      \# grader; writes the reward to /logs/verifier/reward.txt

Harbor supports several sandbox backends, including local Docker and **Daytona**, a service that provides ephemeral remote sandboxes via an API/SDK (create from an image, exec commands, upload/download files, delete).

* Daytona docs: [https\://www\.daytona.io/docs](https://www.daytona.io/docs)

* Daytona Python SDK: [https\://www\.daytona.io/docs/python-sdk](https://www.daytona.io/docs/python-sdk)

### What we've given you

In the repo (https\://github.com/ambitus-ai/harbor-blender-tasks):

* env/ — one Harbor environment. The image is already built and pushed to a registry you can pull from.

* tasks/ — five Harbor tasks for that environment. 

* .env.example — ANTHROPIC\_API\_KEY, DAYTONA\_API\_KEY, DAYTONA\_API\_URL, and registry credentials. Real values will be provided to you.

* README.md — setup / getting started note

## Phase 0 — Run Harbor locally

Get the toolchain working end to end on your machine.

1. Run the oracle agent against all five tasks with harbor run. All five should get a reward of 1\.

2. Run a real model agent (Claude, via Harbor's built-in agent) against at least one task, and get a trial directory with a transcript and a reward.

3. Be able to point at, and explain, the artifacts: where the transcript is, where the reward is, what tests/test.sh does for a given task.

## Phase 1 — The hosted platform

This is the core of the assignment. 

Build and deploy a web service where someone can see tasks for a particular environment, kick off a job with an arbitrary number of rollouts, execute rollouts on Daytona, and visualize the results when they’re finished.

### Required functionality

**Tasks are hosted** 

The five tasks live in your platform with a sensible hosting architecture. Each task must be addressable by ID and jobs should reference said task IDs. 

**Web UI, reachable by a URL we can open**

* Authentication, restricted to users with an “@ambitus.ai” email address

* An environment page that lists the tasks.

* A "create job" form: choose a subset of tasks, a model, and the number of attempts per task (1–10).

* A job page: overall status, a per-run table (task, attempt, status, reward, duration), and a link to each run's transcript.

It does not need to be pretty. Live updates are a nice bonus, not a requirement.

**Job execution**

* Creating a job enqueues tasks × attempts runs.

* Each run executes via Harbor on a Daytona sandbox. 

* Runs execute with bounded, configurable concurrency.

* When a run finishes, its transcript, grader output, and reward sync back to the platform and appear in the UI. The sandbox is deleted.

**API** A minimal programmatic entry point — for example:

POST /jobs  
GET  /jobs/{id}  
GET  /runs/{id}  
GET  /runs/{id}/transcript

The UI can sit on top of these or be separate. The point is that a job can be kicked off without clicking through a form outside of the web app you build.

### Constraints to design for

* The process that starts a run may not be the process that sees it finish — deploys happen, workers crash. Design your state so that a restart neither loses nor duplicates runs.

* Daytona calls can fail or hang. One bad sandbox must not wedge the whole queue.

### Done looks like

We open your URL, create a job with three tasks × two attempts, watch six runs progress to a terminal state, and open at least one transcript. The Daytona dashboard shows sandboxes being created and cleaned up. You can explain — and ideally demonstrate — what happens when the worker is killed in the middle of a job.

## Phase 2 – Extensions

### 2.1 Error handling and observability

* Distinguish **infrastructure failures** (sandbox creation failed, Harbor crashed, sync-back failed) from **task failures** (docker image failures) from **timeouts**. 

* Every failed run shows *why* in the UI — the error, or the last chunk of logs — not just in your server logs.

* A job-level summary: pass rate and counts per status.

### 2.2 Retries

* Infrastructure failures retry automatically, with a cap and backoff. Task failures do **not** (a reward of 0 is a result, not an error).

* The attempt number is visible, and retried runs are linked to the original rather than overwriting it. The original failure record survives.

* A manual "retry" action (button and/or endpoint) for any run in a terminal state.

### 2.3 Cancelling a job mid-flight

* POST /jobs/{id}/cancel and a button in the UI.

* Pending runs never start. Running runs have their Daytona sandbox *actually destroyed* — we'll check the dashboard — and end in a cancelled state, not failed.

* Whatever artifacts exist so far (e.g. a partial transcript) are still synced if available.

* Cancel is idempotent: safe to call repeatedly, and safe to call while a worker is restarting.

### 2.4 Task QA mode

So far the platform evaluates *models*. This phase flips it around to evaluate *tasks*, using rollouts you've already run. Add a QA action for completed jobs:

* QA runs on **completed rollouts**. After a job has been submitted and its runs finish, the user can select completed tasks from that job and run QA on them.  
* The QA agent gets access to the agent traces from every attempt in that job. The user can also give it context: a description of what they want it to look for.  
* The QA agent uses that context and shell commands to inspect the traces, and returns a list of flags, one for every QA issue it noticed. Each flag says what went wrong and what to do about it. For example, if a task's runs keep crashing with OOM errors, the QA agent should flag this and report that the sandbox memory limit needs to be increased.

### If you finish early

Some directions, in no particular order: live log streaming from the sandbox while a run is in progress; enforcing the per-task timeout from task.toml on the platform side; "snapshots" that pin a named set of task versions for reuse across jobs; a simple duration/cost dashboard.

