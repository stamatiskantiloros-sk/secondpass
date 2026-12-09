"""Command line: run, resume, status, models, doctor, unload."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import shutil
import subprocess
import sys
import time
import traceback
from pathlib import Path

from .config import ConfigError, load
from .engines import ps_token
from .evidence import Evidence
from .tune import apply_all
from .pipeline import Pipeline, reset_for_retry
from .router import Router
from .store import Store
from .supervisor import Supervisor, SwapError, origin

EXIT = {"done": 0, "planned": 0, "flagged": 2, "blocked": 3}
SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv", ".mypy_cache", ".pytest_cache"}


class Lock:
    """Only one orchestrator may drive the rig at a time."""

    def __init__(self, path: Path):
        self.path = path
        self.fh = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = open(self.path, "a+")
        try:
            fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.fh.close()
            raise SystemExit(f"another secondpass run is already using this rig (lock: {self.path})")
        return self

    def __exit__(self, *exc):
        fcntl.flock(self.fh, fcntl.LOCK_UN)
        self.fh.close()


def orchestrator_running(cfg) -> bool:
    """True while some secondpass process holds the rig lock."""
    path = cfg.state_dir / "orchestrator.lock"
    if not path.exists():
        return False
    with open(path, "a+") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fh, fcntl.LOCK_UN)
    return False


def shown_status(cfg, job: dict) -> str:
    """A job that says it is running while nothing holds the lock has stopped part-way."""
    if job["status"] in ("new", "running") and not orchestrator_running(cfg):
        return "stopped"
    return job["status"]


def make_log(job_dir: Path, quiet: bool = False):
    job_dir.mkdir(parents=True, exist_ok=True)
    path = job_dir / "run.log"

    state = {"quiet": quiet}

    def log(message: str) -> None:
        line = f"{time.strftime('%H:%M:%S')} {message}"
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
        if state["quiet"]:
            return
        try:
            print(line, flush=True)
        except OSError:
            # The terminal or pipe we were printing to has gone away. A job that may run for
            # hours must not die of that: keep going and keep writing run.log.
            state["quiet"] = True
            try:
                sys.stdout = open(os.devnull, "w")
            except OSError:
                pass

    return log


def copy_input(src: str, workspace: Path) -> None:
    source = Path(src).expanduser()
    if source.is_file():
        shutil.copy2(source, workspace / source.name)
    elif source.is_dir():
        shutil.copytree(
            source, workspace, dirs_exist_ok=True, ignore=lambda _dir, names: [n for n in names if n in SKIP_DIRS]
        )
    else:
        raise SystemExit(f"--input not found: {src}")


def _store(cfg) -> Store:
    return Store(cfg.state_dir / "secondpass.db")


def _execute(cfg, store, job_id: str, quiet: bool = False) -> int:
    job_dir = cfg.state_dir / "jobs" / job_id
    log = make_log(job_dir, quiet)
    with Lock(cfg.state_dir / "orchestrator.lock"):
        try:
            status = Pipeline(cfg, store, job_id, log).run()
        except KeyboardInterrupt:
            return 130
        except Exception:  # a bug or an unexpected environment problem: keep the job resumable
            log("unexpected error:\n" + traceback.format_exc())
            store.set_job(job_id, status="error")
            return 1
    if not quiet:
        try:
            print(f"\njob {job_id}: {status}")
            if status != "planned":
                print(f"report:    {job_dir / 'REPORT.md'}")
                print(f"workspace: {job_dir / 'workspace'}")
            else:
                print(f"plan:      {job_dir / 'plan.json'}  (run 'resume {job_id}' to execute it)")
            sys.stdout.flush()
        except OSError:
            pass
    return EXIT.get(status, 1)


def _detach(cfg, job_id: str) -> int:
    job_dir = cfg.state_dir / "jobs" / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    package_parent = str(Path(__file__).resolve().parent.parent)
    env["PYTHONPATH"] = package_parent + os.pathsep + env.get("PYTHONPATH", "")
    with open(job_dir / "run.log", "a") as sink:
        child = subprocess.Popen(
            [sys.executable, "-m", "secondpass", "resume", job_id, "--config", str(cfg.path), "--quiet"],
            stdout=subprocess.DEVNULL,
            stderr=sink,
            stdin=subprocess.DEVNULL,
            env=env,
            start_new_session=True,
        )
    for _ in range(100):  # wait until the background run has taken the rig lock, or has died
        if orchestrator_running(cfg) or child.poll() is not None:
            break
        time.sleep(0.1)
    print(job_id)
    if child.poll() not in (None, 0):
        print(f"the background run exited at once; see {job_dir / 'run.log'}", file=sys.stderr)
        return 1
    print(f"running in the background; follow it with: python -m secondpass status {job_id} --config {cfg.path}")
    return 0


def _refuse_if_busy(cfg) -> None:
    if orchestrator_running(cfg):
        raise SystemExit(
            f"another secondpass run is already using this rig (lock: {cfg.state_dir / 'orchestrator.lock'})"
        )


def cmd_run(args) -> int:
    cfg = load(args.config)
    _refuse_if_busy(cfg)
    if args.problem_file:
        problem = sys.stdin.read() if args.problem_file == "-" else Path(args.problem_file).read_text(encoding="utf-8")
    else:
        problem = args.problem or ""
    if not problem.strip():
        raise SystemExit("give the problem as an argument or with --problem-file")
    meta = {"checks": args.check or [], "plan_only": bool(args.plan_only)}
    if args.plan_file:
        meta["plan"] = json.loads(Path(args.plan_file).read_text(encoding="utf-8"))
    store = _store(cfg)
    job_id = store.new_job(problem, str(cfg.path), meta)
    workspace = cfg.state_dir / "jobs" / job_id / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    for src in args.input or []:
        copy_input(src, workspace)
    if args.detach:
        return _detach(cfg, job_id)
    return _execute(cfg, store, job_id)


def cmd_resume(args) -> int:
    cfg = load(args.config)
    store = _store(cfg)
    job = store.job(args.job)
    if job is None:
        raise SystemExit(f"no such job: {args.job}")
    _refuse_if_busy(cfg)
    store.set_job(args.job, plan_only=False)
    if args.retry or args.retry_flagged:
        reset_for_retry(cfg, store, args.job, flagged=args.retry_flagged)
    if args.detach:
        return _detach(cfg, args.job)
    return _execute(cfg, store, args.job, quiet=args.quiet)


def _loaded(cfg):
    try:
        record = json.loads((cfg.state_dir / "engine.json").read_text())
    except (OSError, ValueError):
        return None
    pid = record.get("pid")
    if pid and ps_token(pid) != record.get("token"):
        return None
    return record.get("model")


def cmd_status(args) -> int:
    cfg = load(args.config)
    store = _store(cfg)
    if not args.job:
        jobs = store.jobs()
        if args.json:
            print(json.dumps([{"job": j["id"], "status": shown_status(cfg, j), "problem": j["problem"][:200]} for j in jobs], indent=2))
            return 0
        if not jobs:
            print("no jobs yet")
        for j in jobs:
            print(f"{j['id']}  {shown_status(cfg, j):<11}  {j['problem'].strip().splitlines()[0][:70]}")
        return 0
    job = store.job(args.job)
    if job is None:
        raise SystemExit(f"no such job: {args.job}")
    tasks = store.tasks(args.job)
    events = store.events(args.job)
    info = {
        "job": job["id"],
        "status": shown_status(cfg, job),
        "loaded_model": _loaded(cfg),
        "model_loads": sum(1 for e in events if e["kind"] == "load_ok"),
        "failed_loads": sum(1 for e in events if e["kind"] == "load_failed"),
        "report": str(cfg.state_dir / "jobs" / job["id"] / "REPORT.md"),
        "workspace": str(cfg.state_dir / "jobs" / job["id"] / "workspace"),
        "tasks": [
            {k: t.get(k) for k in ("id", "title", "type", "stage", "round", "author", "reviewer", "notes")}
            for t in tasks
        ],
    }
    if args.json:
        print(json.dumps(info, indent=2))
        return 0
    print(f"job {info['job']}: {info['status']}   loaded model: {info['loaded_model'] or 'none'}   "
          f"loads: {info['model_loads']} ok, {info['failed_loads']} failed")
    for t in info["tasks"]:
        print(f"  {t['id']:<6} {t['stage']:<8} round {t['round']}  {t['author']} -> {t['reviewer']}  {t['title'][:50]}")
        for note in t["notes"] or []:
            print(f"         note: {note}")
    return 0


def cmd_wait(args) -> int:
    cfg = load(args.config)
    store = _store(cfg)
    deadline = time.time() + args.timeout if args.timeout else None
    while True:
        job = store.job(args.job)
        if job is None:
            raise SystemExit(f"no such job: {args.job}")
        status = shown_status(cfg, job)
        if status not in ("new", "running"):
            print(status)
            return EXIT.get(status, 1)
        if deadline and time.time() > deadline:
            print("running")
            return 4
        time.sleep(args.every)


def cmd_models(args) -> int:
    cfg = load(args.config)
    router = Router(cfg)
    print(f"scoper: {cfg.routing.scoper}   routing mode: {cfg.routing.mode}\n")
    evidence, tuned = Evidence(cfg), apply_all(cfg)
    for m in cfg.models.values():
        state = "" if m.enabled else "  (disabled)"
        print(f"{m.id}{state}: engine {m.engine.name} [{m.engine.kind}, {m.engine.api}], family {router.family(m)}, "
              f"scores {m.scores}")
        if not m.auto_context:
            print(f"    context: {m.context} tokens (fixed in the config)")
        elif m.context:
            print(f"    context: {m.context} tokens ({tuned.valid(m)['source']})")
        else:
            print("    context: not measured yet ('verify' or the first job will find the largest that works)")
        answer = f"up to {m.max_output_tokens} tokens" if isinstance(m.max_output_tokens, int) else "all the room left in the context"
        print(f"    answers: {answer}")
        if cfg.verification.mode != "off":
            status, why = evidence.status(m)
            print(f"    evidence: {status} ({why})")
    print()
    for ttype in cfg.routing.task_types:
        author, reviewer = router.assign(ttype)
        relation = router.relation(author, reviewer)
        print(f"{ttype:<12} author {author}   second pass {reviewer}" + (f"   ({relation})" if relation else ""))
    return 0


def cmd_doctor(args) -> int:
    cfg = load(args.config)
    print(f"config ok: {cfg.path}")
    print(f"state dir: {cfg.state_dir}")
    problems = 0
    for m in cfg.enabled_models():
        cmd = m.launch_cmd
        if m.engine.kind in ("process", "command") and cmd and shutil.which(cmd[0]) is None and not Path(cmd[0]).exists():
            print(f"  problem: {m.id}: start command {cmd[0]!r} was not found")
            problems += 1
    busy = orchestrator_running(cfg)
    sup = Supervisor(cfg, None, None, log=lambda msg: print(f"  {msg}"), manage=False)
    _print_hardware(sup.snapshot())
    issues = sup._release_problems()
    print("release check now: " + ("clear" if not issues else "; ".join(issues)))
    if not cfg.release.gpu_query_cmd and not cfg.release.ram_available_mb_min:
        print("  note: no release checks are configured ([release] gpu_query_cmd / ram_available_mb_min)")
    cmd_models(args)
    if not args.swap_test:
        print("\nrun 'verify' to load every model once, test it and record the evidence")
        return 1 if problems else 0
    if busy:
        print("\na job is running; not starting verification")
        return 1
    return max(cmd_verify(args), 1 if problems else 0)


def cmd_verify(args) -> int:
    """Load each model, run the verification checks, record the evidence."""
    cfg = load(args.config)
    wanted = list(getattr(args, "models", None) or [m.id for m in cfg.enabled_models()])
    for model_id in wanted:
        if model_id not in cfg.models:
            raise SystemExit(f"no such model in the config: {model_id}")
    _refuse_if_busy(cfg)
    failed = []
    with Lock(cfg.state_dir / "orchestrator.lock"):
        sup = Supervisor(cfg, None, None, log=lambda msg: print(f"  {msg}"))
        sup.discover()
        wanted.sort(key=lambda m: m != sup.current_id)  # start with whatever is already loaded
        for model_id in wanted:
            print(f"\n{model_id}")
            try:
                sup.ensure(model_id, reverify=True, retune=getattr(args, "retune", False))
            except SwapError as exc:
                failed.append(model_id)
                print(f"  FAILED  {exc}")
                continue
            record = sup.evidence.get(model_id) or {}
            measured = sup.tuned.valid(cfg.models[model_id]) if cfg.models[model_id].auto_context else None
            print(f"  context {cfg.models[model_id].context} tokens" + (f" ({measured['source']})" if measured else " (fixed in the config)"))
            for name, check in record.get("checks", {}).items():
                print(f"  ok      {name}: {check['detail']}")
            if record.get("load_seconds") is not None:
                took = record["load_seconds"]
                print(f"  load took {took:g}s (ready_timeout_s is {cfg.models[model_id].ready_timeout:.0f}; "
                      f"about {max(60, took * 3):.0f} would be a safe value)")
        last = sup.current_id
        sup.unload()
        if last and sup.current_id is None and sup.confirm_released():
            sup.evidence.note_release(last)
    print()
    for model_id in wanted:
        status, why = Evidence(cfg).status(cfg.models[model_id])
        print(f"{model_id}: {status} ({why})")
    return 1 if failed else 0


def cmd_unload(args) -> int:
    cfg = load(args.config)
    with Lock(cfg.state_dir / "orchestrator.lock"):
        sup = Supervisor(cfg, None, None, log=lambda _msg: None)
        sup.discover()  # also finds a model that something else started
        current = sup.current_id
        sup.unload(explicit=True)
    print(f"unloaded {current}" if current else "nothing was loaded")
    return 0


def _print_hardware(snap: dict) -> None:
    if snap["loaded"]:
        print(f"loaded model: {snap['loaded']} ({origin(snap['loaded_by'])})")
    else:
        print("loaded model: none recorded")
    if snap["found_serving"]:
        print(f"found serving (not started by secondpass): {', '.join(snap['found_serving'])}")
    if snap["gpu_used_mb"] is not None:
        print(f"GPU memory in use (MB): {snap['gpu_used_mb']}")
    if snap["ram_available_mb"] is not None:
        print(f"RAM available (MB): {snap['ram_available_mb']}")
    for note in snap["notes"]:
        print(f"note: {note}")


def cmd_hardware(args) -> int:
    """Show what is loaded and how full the hardware is. Changes nothing."""
    cfg = load(args.config)
    snap = Supervisor(cfg, None, None, log=lambda _msg: None, manage=False).snapshot()
    snap["job_running"] = orchestrator_running(cfg)
    if args.json:
        print(json.dumps(snap, indent=2))
    else:
        _print_hardware(snap)
        print("a secondpass job is running" if snap["job_running"] else "no secondpass job is running")
    return 0


def main(argv=None) -> int:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", "-c", default=os.environ.get("SECONDPASS_CONFIG", "config/rig.toml"),
                        help="rig config file (default: config/rig.toml or $SECONDPASS_CONFIG)")
    parser = argparse.ArgumentParser(prog="secondpass", description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("run", parents=[common], help="start a new job")
    p.add_argument("problem", nargs="?", help="the problem statement")
    p.add_argument("--problem-file", help="read the problem from a file ('-' for stdin)")
    p.add_argument("--input", action="append", help="file or folder to copy into the job workspace (repeatable)")
    p.add_argument("--check", action="append", help="shell command that must pass on the finished workspace (repeatable)")
    p.add_argument("--plan-file", help="use this plan (JSON) instead of asking a model to scope the problem")
    p.add_argument("--plan-only", action="store_true", help="stop after scoping and routing")
    p.add_argument("--detach", action="store_true", help="run in the background and print the job id")
    p.set_defaults(fn=cmd_run)

    p = sub.add_parser("resume", parents=[common], help="continue a job from its last committed step")
    p.add_argument("job")
    p.add_argument("--retry", action="store_true", help="also retry blocked tasks")
    p.add_argument("--retry-flagged", action="store_true", help="also redo flagged tasks")
    p.add_argument("--detach", action="store_true")
    p.add_argument("--quiet", action="store_true")
    p.set_defaults(fn=cmd_resume)

    p = sub.add_parser("status", parents=[common], help="list jobs, or show one job")
    p.add_argument("job", nargs="?")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_status)

    p = sub.add_parser("wait", parents=[common], help="block until a job stops; exit code tells how it ended")
    p.add_argument("job")
    p.add_argument("--timeout", type=float, default=0, help="give up after this many seconds (exit code 4)")
    p.add_argument("--every", type=float, default=5.0, help="seconds between checks")
    p.set_defaults(fn=cmd_wait)

    p = sub.add_parser("models", parents=[common], help="show the model table and who gets which task type")
    p.set_defaults(fn=cmd_models)

    p = sub.add_parser("doctor", parents=[common], help="check the config and show the routing")
    p.add_argument("--swap-test", action="store_true", help="also run 'verify' for every model")
    p.set_defaults(fn=cmd_doctor)

    p = sub.add_parser("verify", parents=[common], help="load models, test them, and record evidence that they work")
    p.add_argument("models", nargs="*", help="model ids (default: every enabled model)")
    p.add_argument("--retune", action="store_true", help="measure the largest workable context again, even if one is on file")
    p.set_defaults(fn=cmd_verify)

    p = sub.add_parser("unload", parents=[common], help="stop whichever model is loaded")
    p.set_defaults(fn=cmd_unload)

    p = sub.add_parser("hardware", parents=[common], help="show what is already loaded and how full the hardware is")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_hardware)

    args = parser.parse_args(argv)
    try:
        return args.fn(args)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 1
    except BrokenPipeError:  # output was piped into something that stopped reading
        try:
            sys.stdout = open(os.devnull, "w")
        except OSError:
            pass
        return 0
