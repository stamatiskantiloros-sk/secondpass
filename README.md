# secondpass

**Solve a problem with your local models, with a second model checking the first.**

You describe a problem. secondpass splits it into tasks, gives each task to the local
model that is best at that kind of work, and then has a *different* model review the
result, look for mistakes, and fix them. It loads one model at a time, so every model
gets the whole machine.

```mermaid
flowchart LR
    P([Your problem]) --> S[Scope<br/>split into tasks]
    S --> R[Route<br/>pick two models per task]
    R --> G{Evidence gate<br/>do the models work?}
    G --> D[Draft<br/>first model writes]
    D --> V[Second pass<br/>another model reviews and fixes]
    V --> C{Checks pass?}
    C -- yes --> O([Report and files])
    C -- no --> D
```

Four things it is built to guarantee:

1. **One model at a time.** Two models are never loaded together.
2. **Nothing is lost.** Every finished step is saved before the next one starts. If a model
   fails to load, an engine crashes, or the machine reboots, the job picks up where it
   stopped.
3. **No engine is special.** llama.cpp, vLLM, Ollama, LM Studio, Unsloth, Strata, Maya or
   whatever comes next: an engine is a few lines of config.
4. **The whole machine is used.** Each model runs with the largest context your hardware
   can hold, and every answer may use all the room that is left in it. Nothing is capped
   at a "safe" few thousand tokens.

It needs Python 3.11 or newer and nothing else. There is nothing to install.

## Contents

- [Try it in one minute](#try-it-in-one-minute)
- [Set it up for your machine](#set-it-up-for-your-machine)
- [Everyday use](#everyday-use)
- [Reading the result](#reading-the-result)
- [How it works](#how-it-works)
- [Engines](#engines)
- [Using it from an AI agent](#using-it-from-an-ai-agent)
- [Safety and limits](#safety-and-limits)
- [Words used here](#words-used-here)

## Try it in one minute

You do not need a GPU for this. The repo includes a fake engine that pretends to be two
models. Its first draft contains a real bug, so you can watch the second model catch it.

```bash
python3 -m secondpass run --config config/mock.toml "Write fizzbuzz and document it." \
  --check "python3 -c \"import fizzbuzz; assert fizzbuzz.fizzbuzz(15) == 'FizzBuzz'\""
```

What you will see, shortened:

```
tuning reviewer-b: finding the largest context it can run with on this hardware
  32000 tokens: works                   <- this engine reports its context; a test confirms it
reviewer-b passed verification          <- model 1 is tested, then writes the plan
plan: 2 task(s)
tuning author-a: finding the largest context it can run with on this hardware
  65536 tokens: does not work           <- too big for the (fake) hardware
  8192 tokens: works
  36864 tokens: works                   <- the largest that fits
author-a passed verification            <- model 2 is tested before it gets any work
  [t1] draft on author-a: ok            <- it writes both drafts
  [t2] draft on author-a: ok
loading reviewer-b                      <- back to model 1 for both reviews
  [t1] review on reviewer-b: ok         <- it finds the bug ...
  [t1] revise on reviewer-b: ok         <- ... and fixes it
final checks passed
job 20261209-151513-d9bf: done
```

The finished files and a `REPORT.md` are under `state-mock/jobs/<job>/`. Run the same
command again and the measuring and testing are skipped: the results are on file.

To run the test suite: `python3 -m unittest discover -s tests`

## Set it up for your machine

1. **Copy the template.** `cp config/rig.example.toml config/rig.toml`
2. **Describe your engines.** For each one, write the command that starts it. Use the
   command you have already tested by hand. `config/engines.examples.toml` has ready-made
   blocks for llama.cpp, vLLM, Ollama, LM Studio, Unsloth, swap proxies and a GPU box
   reached over ssh.
3. **List your models.** Each model needs:
   - `engine`: which engine runs it
   - `family`: for example `qwen` or `deepseek`. The reviewer is picked from a different
     family, because related models tend to make the same mistakes.
   - `scores`: how good it is at each kind of task. The numbers are yours; base them on a
     few test tasks.
   - `context_max`: the largest context the model itself supports. secondpass searches
     downwards from there for the largest one your hardware can hold.
4. **Check the config.** `python3 -m secondpass doctor`
5. **Measure and prove.** `python3 -m secondpass verify` finds the largest context each
   model can run with, tests the model and saves the results. Jobs refuse to give work to
   a model without this proof (see
   [the evidence gate](#3-it-makes-sure-the-models-work-the-evidence-gate)). The first run
   loads each model several times; after that the results are reused.

A model entry looks like this:

```toml
[[models]]
id = "qwen-flash"
engine = "strata"
family = "qwen"
api_model = "qwen3.8-flash-next"     # the name the server uses for this model
scores = { code = 7, writing = 7, analysis = 8, scope = 8 }
context_max = 262144                 # search for the largest workable context up to here
```

and the engine's start command passes the context size along:

```toml
[engines.strata]
start_cmd = ["/home/you/llm/start-strata.sh", "{port}", "{context}"]
```

Every setting is explained by a comment in `config/rig.example.toml`.

## Everyday use

A typical session:

```bash
# Start a job in the background. It prints a job id.
python3 -m secondpass run --problem-file problem.md --input ./myproject --check "pytest -q" --detach

# Wait for it to finish, then read what happened.
python3 -m secondpass wait <job>
cat state/jobs/<job>/REPORT.md
```

All commands:

| Command | What it does |
|---|---|
| `run "<problem>"` | Start a job. See the options below. |
| `resume <job>` | Continue a job from where it stopped. Add `--retry` to retry blocked tasks, `--retry-flagged` to redo flagged ones. |
| `status [<job>]` | List all jobs, or show one job task by task. `--json` for programs. |
| `wait <job>` | Wait until a job stops. `--timeout SECONDS` to give up waiting. |
| `hardware` | Show which model is loaded right now and how full the GPUs and RAM are. Changes nothing. |
| `models` | Show your models, whether each has valid evidence, and who would get which kind of task. |
| `doctor` | Check the config for mistakes. |
| `verify [model ...]` | Measure each model's largest workable context, test it and save the evidence. Run it after changing a config, an engine or the hardware. `--retune` measures again. |
| `unload` | Stop whichever model is loaded. |

Options for `run`:

| Option | Meaning |
|---|---|
| `--problem-file FILE` | Read the problem from a file instead of the command line. |
| `--input PATH` | Copy a file or folder into the job so the models can read it. Repeatable. |
| `--check "COMMAND"` | A command that must succeed on the finished files, such as a test suite. Repeatable. |
| `--plan-only` | Stop after planning so you can read the plan first. Continue with `resume`. |
| `--plan-file FILE` | Use a plan you wrote yourself instead of asking a model. |
| `--detach` | Run in the background. |

Every command accepts `--config FILE`. The default is `config/rig.toml`.

## Reading the result

Each job ends in one of these states:

| Status | Exit code | What it means | What to do |
|---|---|---|---|
| `done` | 0 | Every task was written, reviewed by a second model, and passed its checks. | Use the files. |
| `flagged` | 2 | There is a result, but something is not fully trusted: a task was not reviewed, or a check still fails. | Read `REPORT.md` before using it. |
| `blocked` | 3 | A model would not load, stay up or pass verification, and no other model could take over. The work done so far is kept. | Fix the engine or config, then `resume <job> --retry`. |
| `stopped` | | The run died part-way, for example in a reboot. | `resume <job>`. Finished steps are not redone. |
| `error` | 1 | Something unexpected went wrong. | Look at the end of `run.log`. |

Where things are, under `state/`:

```
jobs/<job>/REPORT.md       what happened, in plain language
jobs/<job>/workspace/      the finished files
jobs/<job>/tasks/<id>/     each draft, each review, and second-pass.diff:
                           exactly what the second model changed
jobs/<job>/run.log         the full log of the run
jobs/<job>/result.json     the report as data, for programs
evidence.json              proof that each model works, and with which config
tuned.json                 the largest workable context found for each model
engine.json                which model is loaded right now
logs/                      what each engine printed while loading
secondpass.db              every job, task and step, with the raw model output
```

## How it works

### 1. The steps of a job

1. **Scope.** One model (the *scoper*) splits the problem into a few tasks. Each task gets
   a description, a list of things that must be true when it is done, and a type such as
   `code` or `writing`.
2. **Route.** Ordinary code, not a model, picks two models for each task from your score
   table: an *author* to write it and a *reviewer* from a different family to check it.
3. **Draft.** The author writes the task's files in one go.
4. **Second pass.** The reviewer sees the task and the result, but not the author's
   reasoning. It lists what is wrong, then fixes those things itself.
5. **Checks.** Your own commands (compiler, linter, tests) run on the result. If they
   fail, the reviewer gets one try at a fix. If they still fail, the task goes back to the
   author for another round, up to `max_rounds`.
6. **Report.** A report, the finished files, and a diff of what the second pass changed.

### 2. It looks at the machine before touching it

Every `run` and `resume` starts by checking:

- whether an earlier run left a model loaded;
- whether any model in your config is being served right now, even if you started it
  yourself;
- how much GPU memory and RAM are in use.

If one of your models is already running, secondpass uses it instead of reloading it, and
plans around it: that model does the planning if it is good enough at it, wins ties when
models are picked for tasks, and does its work first. It is only stopped when another
model needs the hardware. If the job never needs another model, it is left running, just
as you had it.

Anything secondpass does not recognise is reported and left alone. It never kills a
program it cannot identify.

<details>
<summary>Details and settings</summary>

- "Good enough at planning" means its `scope` score is within `reuse_margin` of the
  configured scoper's. Give your models a `scope` score to control this.
- `discovery.stop_adopted = false` means secondpass will never stop a model you started.
  Other models then cannot load, and their tasks wait as `blocked` until you stop it.
- For an engine that runs one server per model (kind `process`), secondpass asks the
  model's own address and compares the model name it lists with `api_model`. Servers that
  hold many models (Ollama, LM Studio, swap proxies) need `loaded_url` or `loaded_cmd` so
  secondpass can ask which one is in memory. The examples file has both.

</details>

### 3. It makes sure the models work (the evidence gate)

A model can load and still be broken: launched with a smaller context window than you
configured, or unable to answer in the format the pipeline needs. So no model is given a
task until it has passed these tests with its current config:

| Test | What it shows |
|---|---|
| Load and canary | The engine starts and answers a question with a known answer. |
| Identity | The server says it holds the model your config names. |
| JSON | It can return a JSON object exactly as asked. Plans and reviews are JSON. |
| Files | It can return a file in the expected format. Every draft uses it. |
| Context | It still remembers the start of a long prompt. This catches a context window smaller than `context_tokens`. |
| Release | After it is stopped, the GPUs and RAM are free again. |

The result is saved in `state/evidence.json` together with a fingerprint of the config
that was tested. If you change the launch command, the context size, the model name, or
upgrade the engine, the old proof no longer counts and the model is tested again. Proof
also expires after `max_age_days`.

Right after planning, secondpass checks that every model in the plan has valid proof.
What happens when some is missing depends on `[verification] mode`:

| Mode | Behaviour |
|---|---|
| `before_work` (default) | The missing models are loaded and tested before any task starts. A model that fails gets no work, and its tasks go to another model. |
| `on_load` | Each model is tested the first time it is loaded. Cheaper, but a broken reviewer is only found after the drafts are written. |
| `strict` | Nothing is tested during a job. Without proof nothing is loaded, and the job is `blocked` until you run `verify`. |
| `off` | No proof needed. |

In `before_work` mode the first job after a config change costs some extra model loads.
Later jobs reuse the proof. Running `secondpass verify` beforehand avoids the cost at job
time altogether.

### 4. It uses the largest context your hardware can hold

The *context* is how much text a model can handle in one request: the prompt and the
answer together. It decides how much a model can read and how much it can write, so
secondpass does not settle for a small fixed number.

**Finding the context.** By default (`context_tokens = "auto"`) the largest workable
context is measured for each model, in one of two ways:

| If the start command | secondpass |
|---|---|
| contains `{context}` | starts the engine with different sizes, beginning at `context_max`, and keeps the largest one that loads and passes a memory test: a passphrase at the very start of a prompt that fills most of the window, and a question about it at the end. |
| has no `{context}` | lets the engine choose, then finds out what it chose: it asks the server where the server says, and confirms with the same memory test. If the server does not say, it sends longer and longer prompts until one fails. |

The result is kept in `state/tuned.json`. It is measured again when the start command, the
engine version, the search bounds or the hardware change (the `hardware_cmd` in `[tuning]`
notices a new GPU).

**Using the context.** Prompt and answer share the window, so the most an answer can be
is whatever the prompt leaves. With `max_output_tokens = "auto"` (the default) every
request asks for all of that room. When input files are pasted into a prompt, they may
fill up to 65% of the context; the rest is kept for the answer (`output_share`).

**What it costs.** The search loads a model several times, once per model. `verify` does
it ahead of time. There is no overall time limit on a request by default, because a long
answer on local hardware can legitimately take hours; `stall_timeout_s` still catches an
engine that has stopped producing output.

> **Bigger is not always better.** A larger context needs more memory. On a machine that
> is already full, that memory may come out of what the model itself uses on the GPU, and
> generation gets slower. If a model is too slow at its largest context, lower
> `context_max`, or set `context_tokens` to a number you choose.

### 5. It works around the one-model limit

Switching models is slow, so work is organised by model, not by task. The scheduler does
everything the loaded model can do before switching, then loads the model with the most
work waiting.

For example, with five independent tasks that share an author and a reviewer, a
task-by-task approach would switch models ten times. secondpass loads three times in
total: once to plan, once for all five drafts, once for all five reviews.

Tasks that depend on each other cost extra switches, so the scoper is told to avoid
dependencies where it can.

### 6. Switching models safely

Each switch has four steps, and each is checked:

1. Stop the old engine.
2. Wait until the GPUs and RAM are really free.
3. Start the new engine and wait until it is ready.
4. Ask it a question with a known answer.

### 7. When things go wrong

| Problem | What secondpass does |
|---|---|
| The old engine has not let go of memory | Waits, then fails the load cleanly instead of running out of memory. |
| A model hangs, crashes or answers wrongly while loading | Tries again, then gives up on that model for this run. |
| A model is given up on | Its tasks go to its `fallback` model, then to the next best model in your table. |
| No other model can take over | Those tasks become `blocked`, with their work kept. Everything else carries on. |
| A context size is too large for the machine | The search tries the next smaller size. Only a model that cannot run at any size is given up on. |
| A model loads but is misconfigured | It fails the evidence tests before getting any work. |
| An engine dies in the middle of a request | The engine is reloaded and the step is repeated. |
| A model's answer is unusable or cut off | It is told what was wrong and asked again. |
| The review cannot be completed | The task is `flagged` and the unreviewed draft is kept. |
| A model was already running when the job started | It is used first, and stopped only when another model needs the hardware. |
| Something unknown is using the GPUs | It is reported and left alone. Loads wait for it, then fail cleanly. |
| The orchestrator is killed or the machine reboots | `resume` continues from the last finished step. |
| Your terminal closes | The job keeps running and keeps writing `run.log`. |

## Engines

An engine is described in config, never in code. There are four kinds:

| Kind | Use it when | You write |
|---|---|---|
| `process` | secondpass should start the server itself and stop it afterwards. | The start command. |
| `command` | The server is started by something else: systemd, docker, a CLI, ssh. | A start command and a stop command. |
| `http` | The server is always running and loads models through its own web API, like Ollama. | The load and unload requests. |
| `external` | Something else decides what is loaded, like a swap proxy. | Only the address. |

Optional settings for any engine:

| Setting | Purpose |
|---|---|
| `api` | `"openai"` (the default) or `"anthropic"`, depending on which API the server speaks. |
| `ready_path` or `ready_cmd` | How to tell the server is ready. |
| `loaded_url` or `loaded_cmd` | How to ask which model is in memory. |
| `version_cmd` | A command that prints the engine version, so an upgrade triggers new tests. |
| `context_url` | A page where the server reports its context size, for engines that choose it themselves. |
| `env`, `cwd`, `api_key_env` | Environment, working folder, and the name of a variable holding an API key. |

If an engine needs something none of this covers, write a small Python class and point
to it with `adapter = "module:Class"`. `examples/custom_adapter.py` shows how.

Some engines manage memory on their own: they unload when idle, or hold on to most of the
free RAM. Turn that off where you can, or allow for it in the `[release]` settings, so
that secondpass is the only thing deciding what is loaded.

## Using it from an AI agent

`SKILL.md` contains instructions written for an agent. Point your agent at this folder, or
add the folder to your agent harness as a skill. The agent writes the problem to a file,
starts a background job, waits, and reads the report.

One thing to get right: secondpass needs the machine to itself. If the agent driving it
is itself a local model on the same hardware, the first model switch will unload the
agent. Drive secondpass from an agent whose model runs somewhere else, or use the
commands directly.

## Safety and limits

- **Models only write files.** Their output goes into the job's own folder. A file path
  that tries to leave that folder is rejected, and no command suggested by a model is
  ever run.
- **Your checks run model-written code.** A test suite executes what the models wrote. Run
  secondpass as an unprivileged user or in a container if that matters to you.
- **One job at a time.** A second job is refused while one is running.
- **Authors have no tools.** Each task must fit in a single response, so large problems
  depend on good planning. Use `--plan-only` to read the plan before spending hours on it.
- **Routing is only as good as your scores.** Re-test your models after upgrading an engine.
- **The largest context can be slow.** See the note under "largest context" above.
- **Token counts are estimates between measurements.** If a server rejects a request as
  too long, secondpass asks for a shorter answer and tries again.
- **Linux and macOS only.**
- **Tested against the bundled fake engine**, not against every real engine. Run `verify`
  on your own setup before relying on it.

## Words used here

| Word | Meaning |
|---|---|
| Engine | The program that runs a model and answers requests: llama.cpp, Ollama, and so on. |
| Scoper | The model that splits the problem into tasks. |
| Author | The model that writes a task's first version. |
| Reviewer, second pass | A different model that checks the author's work and fixes it. |
| Family | A group of related models, such as all Qwen models. Author and reviewer come from different families when possible. |
| Context | How much text a model can handle in one request, prompt and answer together, counted in tokens. |
| Evidence | A saved test result showing that a model works with its current config. |
| Adopted model | A model that was already running when the job started and is used as it is. |
| Swap, switch | Unloading one model and loading another. |
