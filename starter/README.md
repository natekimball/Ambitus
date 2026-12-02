# Blender tasks in Harbor format

Headless Blender 4.5.7 environment and six [Harbor](https://harborframework.com) tasks. The agent builds a scene with `bpy` scripts and renders it; the grader checks the saved `.blend` programmatically and, when `ANTHROPIC_API_KEY` is set, has an LLM judge score the render against the visual criteria.

```
tasks/<name>/
├── task.toml             resources, timeouts, verifier env
├── instruction.md        prompt shown to the agent
├── environment/          Dockerfile (same for every task; ubuntu + official Blender tarball) + assets/ → /app/starting_assets
├── solution/             oracle: golden.blend + solve.json, or a bpy script
└── tests/                test.sh, rubric.json, checks.py, grade.py, judge.py
```

| Task | Deliverables | Notes |
|---|---|---|
| `red-cube` | `red_cube.blend`, `output.png` 640x480 | smoke test, ~1 min end to end |
| `mushroom-cluster` | `mushroom_cluster.blend`, `output.png` Eevee 1920x1080 | |
| `knife-board` | `knives.blend`, `output.png` | strict object naming, UV checks |
| `dynamic-water` | `dynamic_water_body.blend`, `output.mp4` 250 frames @ 24 fps | physics + video, slow |
| `coffee-mug` | `coffee_mug_scene.blend`, `output.png` Cycles 1080x1080 | |
| `microwave` | `microwave.blend`, `output.png` Cycles 1920x1080 | largest asset set |

## Usage

```bash
uv tool install harbor
cp .env.example .env                                   # fill in keys

harbor run -p tasks/red-cube --agent oracle --env-file .env
harbor run -p tasks --agent oracle --env-file .env -n 2
harbor run -p tasks/red-cube --agent claude-code --model anthropic/claude-sonnet-5 --env-file .env
harbor run -p tasks/red-cube --agent claude-code --model anthropic/claude-sonnet-5 --env-file .env -e daytona
```

Each trial lands in `jobs/<job>/<task>__<id>/`: transcript under `agent/`, `reward.txt` and per-criterion `report.json` under `verifier/`, `result.json` at the top.

## Grading

`tests/rubric.json` lists weighted criteria, each `programmatic` or `visual`.
`grade.py` runs inside Blender and evaluates programmatic criteria via same-named functions in `checks.py`.
`judge.py` sends the render (or three video frames) and the visual criteria to `JUDGE_MODEL`; without an API key they are skipped.
Reward = passed weight / evaluated weight; 0 if a deliverable is missing.

## Editing

Shared files live in `_shared/`; `tools/sync.sh` copies them into every task. A task with `solution/.custom` keeps its own oracle.

The environment is self-contained: every task's Dockerfile builds from `ubuntu:24.04` and downloads the sha256-pinned Blender 4.5.7 tarball (official host, then mirrors) — no private registry or prebuilt image is needed. The Blender layers are identical across tasks, so Docker's layer cache builds them once (~4 min on Apple silicon, mostly the emulated apt/tar steps) and later tasks only add their `assets/`.

## Maintainer notes

- Blender is x86-64 only, so the image is pinned to `linux/amd64`. On Apple silicon it runs emulated: minutes per render, and keep `-n` ≤ 2 (Docker Desktop's VM is ~8 GB; each task declares 4 GB, over-subscription OOM-kills Blender with exit 137).
- `solve.json`: `samples`, `time_limit_sec`, `scale` apply at render time only; `resolution`, `fstop`, `relink` are saved into the `.blend`.
- Golden provenance: `coffee-mug` was an unpulled LFS pointer in the source repo (pulled; authored at 3000x3000 f/15, oracle sets 1080x1080 f/2.8). `knife-board` had `hooning_steel` (renamed). `microwave` references images from the artist's disk (oracle relinks them to kit assets).
- Validation, 2026-08-23. Programmatic only: every task's oracle scores 1.0. With the judge on, goldens that do not fully satisfy their own prompts score lower; the verdicts were checked against the renders and are correct.

  | Task | judge on | judge failures |
  |---|---|---|
  | red-cube | 1.00 | |
  | mushroom-cluster | 0.74–1.0 | one borderline criterion flips between runs |
  | dynamic-water | 0.79 | golden's raindrops are ~1 cm, invisible to the judge at any tested scale |
  | knife-board | 0.69 | golden has no metal foundation or slanted base |
  | microwave | 0.48 | golden has no legs, labels, or clean window |
  | coffee-mug | 0.38 | golden's marble/stone textures are not in the kit (renders magenta) |

  Model rollouts (claude-code, claude-sonnet-5): `red-cube` 1.0 in 94 s ($0.10); `mushroom-cluster` 0.78 in 28 min emulated ($1.89). Transcripts did not touch `/tests`, `/logs`, or `/solution`.
- Validation, 2026-08-30 (self-contained image, no GHCR base): `--no-cache` build from scratch 4 min on Apple silicon; `red-cube` oracle 1.0 in 4m07s including build; `red-cube` claude-code (claude-sonnet-5) 1.0 in 4m17s ($0.14).
- The judge is not deterministic; the programmatic layer is the stable signal. `mushroom-cluster/spots_and_gills` asks about cap undersides, which one render rarely shows.
