# secondpass

Give it a problem. It scopes the problem into tasks, hands each task to the local model
best suited to it, then has a second, different model review the result adversarially and
fix or improve it. Only one model is ever loaded, so each one can use the whole rig.

- Python 3.11+, standard library only. Nothing to install.
- Engine-agnostic: an engine is a few lines of config (how to start it, how to tell it is
  ready, how to stop it, which API dialect it speaks).
- Every finished step is committed to SQLite before the next one starts. A failed model
  switch, a crashed engine or a killed run costs one retry, not the job.

## Try it without a GPU

`config/mock.toml` uses a fake engine whose first draft contains a real bug.

```bash
python3 -m secondpass run --config config/mock.toml "Write fizzbuzz and document it." \
  --check "python3 -c \"import fizzbuzz; assert fizzbuzz.fizzbuzz(15) == 'FizzBuzz'\""
```

You will see three model loads (plan, both drafts, both reviews), the reviewer catching
the bug, and a `REPORT.md` plus the finished files under `state-mock/jobs/<job>/`.

Run the tests with `python3 -m unittest discover -s tests`.

## Set it up for your rig

1. Copy `config/rig.example.toml` to `config/rig.toml`.
2. For each engine, put the launch command you have tested by hand into the config (or
   into a small script the config calls). `config/engines.examples.toml` has recipes for
   llama.cpp, vLLM, Ollama, LM Studio, Unsloth, swap proxies and a remote rig over ssh.
3. List your models with their engine, family and scores per task type.
4. `python3 -m secondpass doctor` checks the config and shows who would get what.
5. `python3 -m secondpass doctor --swap-test` loads every model once, runs the canary,
   unloads it, and tells you how long each load took so you can set the timeouts.

## Commands

```
run "<problem>"      start a job        --problem-file F   --input PATH   --check "CMD"
                                        --plan-file F      --plan-only    --detach
resume <job>         continue a job     --retry (blocked tasks)   --retry-flagged   --detach
status [<job>]       list jobs / show one                          --json
wait <job>           block until the job stops                     --timeout S
models               the model table and the routing it produces
doctor               check the config                              --swap-test
unload               stop whichever model is loaded
```

All take `--config FILE` (default `config/rig.toml`, or `$SECONDPASS_CONFIG`).

Exit codes of `run`, `resume` and `wait`: 0 done, 2 flagged, 3 blocked, 1 error, 4 wait timed out.

## How a job runs

1. **Scope.** The scoper model turns the problem into a few tasks: a spec, checkable
   acceptance criteria, input and output files, dependencies, and a task type.
2. **Route.** Code, not a model, picks the author for each task from your score table and
   picks the second-pass model from a different family. (`routing.mode = "scoper"` lets the
   scoper propose models; `--plan-file` lets you write the plan yourself.)
3. **Draft.** The author writes the task's files in one response.
4. **Second pass.** The reviewer sees the spec, the criteria and the files, never the
   author's notes. It returns structured findings, then applies its own fixes and
   improvements. `tasks/<id>/second-pass.diff` shows exactly what it changed.
5. **Checks.** Your compilers, linters or tests run on the result. If they fail, the loaded
   model gets a try at fixing it; if they still fail, the task goes back to the author for
   another round, up to `max_rounds`.
6. **Report.** `REPORT.md`, `result.json` and the finished files in `workspace/`.

### Scheduling around the one-model limit

Work is scheduled by model, not by task. Each time round, the scheduler looks at every step
that is ready, stays on the loaded model while it has anything to do, and otherwise loads the
model with the most waiting work. Two independent tasks with the same author and reviewer
cost three loads in total, however many tasks there are. Dependencies cost extra switches,
so the scoper is told to avoid them.

### What a model switch involves

1. Stop the old engine (stop command, then SIGTERM, then SIGKILL on its process group).
2. Wait until the hardware is really free: every GPU below `gpu_used_mb_max`, system RAM
   above `ram_available_mb_min`.
3. Start the new engine and wait for its readiness check, failing fast if the process dies.
4. Send a canary prompt with a known answer.

| What goes wrong | What happens |
|---|---|
| Old engine has not released VRAM or RAM | The new load waits, then fails cleanly instead of running out of memory |
| Load hangs, crashes or fails the canary | Retried `swap_retries` times, then the model is marked unavailable for this run |
| A model is unavailable | Its tasks move to its `fallback`, then to the next best model in the table |
| No replacement exists | Those tasks become `blocked` with their work kept; everything else continues |
| Engine dies mid-request | The stream stalls or breaks, the engine is reloaded and the step is retried |
| Output is unusable or cut off | The model gets a repair request, `output_retries` times |
| The second pass cannot be completed | The task is `flagged` and the unreviewed draft is kept |
| Orchestrator is killed or the box reboots | `resume` continues from the last committed step and reuses the model if it is still loaded |

`blocked` means "fix the engine, then `resume <job> --retry`". `flagged` means "there is a
result, but read the report before trusting it".

## Engines

Nothing in the code knows about any particular engine.

| Kind | Use it for | You provide |
|---|---|---|
| `process` | A server secondpass should start and own | `start_cmd` |
| `command` | systemd, docker, a CLI, ssh to another box | `start_cmd`, `stop_cmd` |
| `http` | A daemon that loads and unloads over its own API | `load_request`, `unload_request` |
| `external` | A swap proxy or any always-on endpoint | just `base_url` |

Each engine also has `api = "openai"` (`/chat/completions`) or `"anthropic"` (`/messages`),
a readiness check (`ready_path` or `ready_cmd`), and optional `env`, `cwd`, `api_key_env`.
For anything else, write a small adapter class and name it with `adapter = "module:Class"`;
`examples/custom_adapter.py` shows one.

Engines that manage memory themselves (idle unload, pinning most free RAM, restarting on a
context change) should have those behaviours turned off or accounted for in the `[release]`
thresholds, so the supervisor is the only thing deciding what is loaded.

## Using it from an agent

`SKILL.md` is written for an agent harness: point the agent at this folder, or add the
folder as a skill. The agent writes the problem to a file, starts a detached run, waits,
and reads `REPORT.md`.

One thing to get right: secondpass needs the rig to itself. If the agent driving it is
itself a local model on the same hardware, the first model load will evict it. Drive
secondpass from an agent whose model runs somewhere else, or run the CLI directly.

## Files

```
state/secondpass.db              jobs, tasks, every step and its raw output, engine events
state/engine.json                which model is loaded right now
state/logs/                      engine stdout/stderr, one file per load
state/jobs/<job>/REPORT.md       what happened
state/jobs/<job>/result.json     the same, for programs
state/jobs/<job>/workspace/      the finished files
state/jobs/<job>/tasks/<id>/     each draft, each review, the final files, second-pass.diff
state/jobs/<job>/run.log         the run's log
```

## Limits worth knowing

- Authors have no tools and work in one response per task. Big problems need good scoping;
  use `--plan-only` to read the plan before spending hours on it.
- Routing is only as good as your `scores`. Base them on a handful of your own test tasks,
  and re-run those after upgrading an engine.
- Checks run code the models wrote. Run secondpass as an unprivileged user or in a
  container if that matters on your machine.
- Model output is only ever written as files inside the job workspace. Paths that try to
  leave it are rejected, and no command suggested by a model is ever run.
- POSIX only (Linux, macOS).
