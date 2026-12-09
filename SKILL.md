---
name: secondpass
description: Solve a problem on the user's local models with scoping, delegation and an adversarial second pass by a different model. Use when the user asks to run something through their local rig, local models, or "secondpass".
---

# secondpass

`secondpass` is a command-line orchestrator in this folder. You give it a problem; it
plans tasks, gives each to the best local model, has a second model review and fix each
result, runs checks, and writes a report. It loads one model at a time and can take
hours. Your job is to hand it a well-stated problem, wait, and report back accurately.

Run every command from this folder. Python 3.11+ is the only requirement.

## Before the first run

1. A rig config must exist, normally `config/rig.toml`. If it does not, tell the user and
   point them at `config/rig.example.toml`. Do not invent engine commands or model names.
   To demonstrate without GPUs, use `--config config/mock.toml`.
2. Run `python3 -m secondpass doctor --config <config>`. If it reports problems, show them
   to the user and stop. It also lists each model's evidence state. Models without valid
   evidence are verified before they get any work; with `mode = "strict"` the job stops
   instead, and you need `python3 -m secondpass verify --config <config>` first. `verify`
   loads every model, and for a model whose context has not been measured yet it loads it
   several times to find the largest context that works, so tell the user it takes a while.
3. `python3 -m secondpass hardware --config <config>` shows what is loaded right now. A
   configured model that is already being served is fine: the job detects it, uses it
   first and plans around it. If the output notes GPU memory in use by something the
   config does not describe, tell the user before starting; secondpass will not stop it.
4. If you yourself are a model running on the same hardware, say so and stop: a job
   would unload you as soon as it needs a different model.

## Running a job

1. Write the problem to a file. Include everything a model with no tools and no access to
   this conversation needs: the goal, constraints, interfaces, file names, what "done"
   means. Do not shorten what the user asked for.
2. Start it in the background:

   ```bash
   python3 -m secondpass run --config config/rig.toml --problem-file problem.md --detach
   ```

   Useful additions:
   - `--input PATH` copies existing files or a folder into the job (repeatable).
   - `--check "COMMAND"` must pass on the finished files, for example `--check "pytest -q"`
     (repeatable). Only add checks the user would agree to run.
   - `--plan-only` stops after planning. Use it for large jobs, show the user
     `state/jobs/<job>/plan.json`, and continue with `resume <job> --detach`.

   The first line printed is the job id.
3. Wait for it:

   ```bash
   python3 -m secondpass wait <job> --config config/rig.toml --timeout 3600
   ```

   Exit code 0 means done, 2 flagged, 3 blocked, 1 error, 4 still running (wait again).
   `python3 -m secondpass status <job> --json` shows per-task progress at any time.

## When it stops

Read `state/jobs/<job>/REPORT.md` first. The finished files are in
`state/jobs/<job>/workspace/`. (The state folder is whatever `state_dir` is in the config.)

| Status | Meaning | What to do |
|---|---|---|
| `done` | Every task was drafted, reviewed and passed its checks | Give the user the result and summarise what the second pass changed |
| `flagged` | There is a result, but a task was not reviewed, or checks still fail | Report exactly which tasks and why, from the report. Do not present it as finished |
| `blocked` | A model would not load, stay up or pass verification, and nothing could replace it | Show the errors from the report (load failures, failed checks). After the user fixes the engine or config: `resume <job> --retry --detach` |
| `stopped` | The run died part-way (reboot, kill) | `resume <job> --detach`; finished steps are not redone |
| `error` | Unexpected failure | Show the end of `state/jobs/<job>/run.log` |

## Rules

- One job at a time. A second run exits with a message about the lock; do not remove
  the lock file.
- Never edit files under the state folder while a job is running.
- Do not change `config/rig.toml` unless the user asks.
- Report what the report says. If the second pass was a self-review, or a task was
  flagged, say so.
- To free the hardware: `python3 -m secondpass unload --config <config>`.
