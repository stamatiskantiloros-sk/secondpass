"""Keeps exactly one model loaded and makes every switch verifiable.

Before anything is loaded, the supervisor looks at what is already there: the engine a
previous run left behind, any configured model that is being served right now (whoever
started it), and how full the GPUs and RAM are. A model found serving is adopted and used
as it is; it is only stopped when a switch to another model actually needs the hardware.

A switch is: stop the old engine, confirm the hardware was actually released, start the
new engine, wait until it answers, then send a canary prompt with a known answer. Any
failure is retried a bounded number of times; after that the model is marked unavailable
for this run and the pipeline routes around it.
"""
from __future__ import annotations

import json
import re
import secrets
import subprocess
import time

from . import client, tune
from .engines import EngineError, kill_pid, make_engine
from .evidence import Evidence, verify_model


def origin(loaded_by) -> str:
    return "started by secondpass" if loaded_by == "secondpass" else "started outside secondpass"


class SwapError(Exception):
    """A model could not be brought up (or kept up) after all retries."""


class Supervisor:
    def __init__(self, cfg, store=None, job_id=None, log=print, manage: bool = True):
        """manage=False only looks: it never stops or cleans up anything (for status commands)."""
        self.cfg = cfg
        self.store = store
        self.job_id = job_id
        self.log = log
        self.state_file = cfg.state_dir / "engine.json"
        self.engine = None
        self.strays = []  # other models found serving alongside the loaded one
        self.unavailable = {}  # model id -> reason
        self.loads = 0
        self.evidence = Evidence(cfg)
        self.tuned = tune.apply_all(cfg)  # gives every model its working context, where one is known
        self._load_seconds = {}
        self._warned = set()
        cfg.state_dir.mkdir(parents=True, exist_ok=True)
        self._adopt(cleanup=manage)

    @property
    def current_id(self):
        return self.engine.model.id if self.engine else None

    # public ---------------------------------------------------------------
    def ensure(self, model_id: str, reverify: bool = False, retune: bool = False):
        """Make model_id the loaded model, at the largest context it supports here and with
        evidence that it works. Returns its config or raises SwapError."""
        model = self.cfg.models[model_id]
        if model_id in self.unavailable:
            raise SwapError(f"{model_id} is unavailable: {self.unavailable[model_id]}")
        needs_tuning = model.auto_context and (retune or not self.tuned.apply(model))
        if self.cfg.verification.mode == "strict" and not reverify:
            if needs_tuning:  # refuse here, before anything is loaded
                reason = (
                    f"the largest context {model.id} can run with has not been measured for its current "
                    f"launch config and hardware. Run 'secondpass verify {model.id}'"
                )
                self.mark_unavailable(model.id, reason)
                raise SwapError(reason)
            self._require_evidence(model)
        if needs_tuning:
            self._tune(model)
        elif not (self.current_id == model_id and self._healthy()):
            if self.current_id == model_id:
                self.log(f"{model_id} is loaded but not answering; reloading it")
            self._load(model)
        self._require_evidence(model, reverify)
        return model

    def lacks(self, model):
        """Why this model may not be given work yet, or None if it is ready to be used."""
        if model.auto_context and not self.tuned.apply(model):
            return "the largest context it can run with has not been measured on this hardware"
        if self.cfg.verification.mode != "off":
            state, why = self.evidence.status(model)
            if state != "valid":
                return why
        return None

    # loading --------------------------------------------------------------
    def _load_once(self, model) -> None:
        """One attempt at a full switch to this model. Raises EngineError."""
        previous = self.current_id
        self._unload()
        self._stop_strays()
        if model.engine.kind != "external":
            self._wait_released()
            if previous and previous != model.id:
                self.evidence.note_release(previous)
        self._start(model)
        self._canary(model)

    def _load(self, model) -> None:
        """Switch to this model, retrying a bounded number of times. Raises SwapError."""
        last = None
        for attempt in range(1, 2 + self.cfg.run.swap_retries):
            started = time.time()
            self.log(f"loading {model.id} (attempt {attempt})")
            try:
                self._load_once(model)
            except EngineError as exc:
                last = exc
                self.log(f"loading {model.id} failed: {exc}")
                self._event("load_failed", model=model.id, attempt=attempt, error=str(exc))
                self._unload(force=True)
                continue
            self.loads += 1
            seconds = round(time.time() - started, 1)
            self.log(f"{model.id} is ready ({seconds}s)")
            self._event("load_ok", model=model.id, attempt=attempt, seconds=seconds, context=model.context)
            self._load_seconds[model.id] = seconds
            return
        self.mark_unavailable(model.id, str(last))
        raise SwapError(f"{model.id}: {last}")

    # finding the largest workable context ---------------------------------
    def _tune(self, model) -> None:
        self.log(f"tuning {model.id}: finding the largest context it can run with on this hardware")
        trials, state = [], {"phrase": f"OPAL-{secrets.randbelow(9000) + 1000}"}
        relaunch = model.launch_tunable and (self.current_id != model.id or self._may_stop(self.engine))
        try:
            if relaunch:
                context, source = self._tune_by_launch(model, trials, state)
            else:
                context, source = self._measure_served(model, trials, state)
        except EngineError as exc:
            reason = f"tuning failed: {exc}"
            self._event("tuned", model=model.id, ok=False, error=str(exc), trials=trials)
            self.log(f"{model.id} {reason}")
            self._unload(force=True)
            self.mark_unavailable(model.id, reason)
            raise SwapError(f"{model.id} {reason}") from exc
        self.tuned.record(model, context, source, state.get("cpt", 4.0), state.get("exact", False), trials)
        self.tuned.apply(model)
        self._event("tuned", model=model.id, ok=True, context=context, source=source, trials=trials)
        self.log(f"{model.id}: context set to {context} tokens ({source})")

    def _tune_by_launch(self, model, trials: list, state: dict) -> tuple:
        """The launch command takes {context}: start the engine with different sizes and keep
        the largest that loads and passes a recall test filling most of the window."""
        step = max(1024, model.context_step)
        snap = lambda value: max(step, (int(value) // step) * step)  # noqa: E731
        high, low = snap(model.context_max), snap(model.context_min)
        loaded_at = None

        def trial(context: int) -> bool:
            nonlocal loaded_at
            model.context = context
            try:
                self._load_once(model)
                loaded_at = context
                if "cpt" not in state:
                    state["cpt"], state["exact"] = tune.calibrate(model)
                ok, detail = tune.recall(model, int(context * self.cfg.tuning.fill), state["cpt"], state["phrase"])
            except EngineError as exc:
                ok, detail = False, " ".join(str(exc).split())[:260]
                self._unload(force=True)
                loaded_at = None
            trials.append({"context": context, "ok": ok, "detail": detail})
            self.log(f"  {context} tokens: {'works' if ok else 'does not work'} ({detail})")
            return ok

        if trial(high):
            best = high
        elif high == low or not trial(low):
            raise EngineError(f"it does not run even with a context of {low} tokens: {trials[-1]['detail']}")
        else:
            good, bad = low, high
            while bad - good > step and len(trials) < self.cfg.tuning.max_trials:
                middle = snap((good + bad) // 2)
                if middle <= good or middle >= bad:
                    break
                if trial(middle):
                    good = middle
                else:
                    bad = middle
            best = good
        model.context = best
        if loaded_at != best or not self._healthy():
            self._load(model)
        return best, "the largest that loads and passes a recall test filling most of it"

    def _measure_served(self, model, trials: list, state: dict) -> tuple:
        """The engine picks its own context: find out what it is from the running server."""
        if not (self.current_id == model.id and self._healthy()):
            self._load(model)
        state["cpt"], state["exact"] = tune.calibrate(model)

        def works(tokens: int) -> bool:
            ok, detail = tune.recall(model, tokens - 1500, state["cpt"], state["phrase"])
            trials.append({"context": tokens, "ok": ok, "detail": detail})
            self.log(f"  {tokens} tokens: {'works' if ok else 'does not work'} ({detail})")
            if not ok and not self._healthy():  # the long prompt took the engine down
                self._load(model)
            return ok

        reported = tune.reported_context(model)
        if reported and works(reported):
            return reported, "reported by the server and confirmed by a recall test"
        step = max(1024, model.context_step)
        cap = model.context_max or reported or self.cfg.tuning.probe_cap_tokens
        good, bad, size = 0, None, max(step, model.context_min)
        while size <= cap and len(trials) < self.cfg.tuning.max_trials:
            if works(size):
                good, size = size, size * 2
            else:
                bad = size
                break
        if not good:
            raise EngineError(f"it cannot handle even a {model.context_min}-token prompt: {trials[-1]['detail']}")
        while bad and bad - good > max(step, good // 10) and len(trials) < self.cfg.tuning.max_trials:
            middle = ((good + bad) // 2 // step) * step
            if middle <= good or middle >= bad:
                break
            if works(middle):
                good = middle
            else:
                bad = middle
        if state["exact"]:
            return good, "measured with recall tests on the running server"
        return int(good * 0.85), "measured with recall tests on the running server (token counts estimated, 15% kept back)"

    def recover(self, model_id: str):
        """After a failed call: keep the engine if it is healthy, otherwise reload it."""
        if self.current_id == model_id and self._healthy():
            return self.cfg.models[model_id]
        self._unload(force=True)
        return self.ensure(model_id)

    def mark_unavailable(self, model_id: str, reason: str) -> None:
        self.unavailable[model_id] = reason
        self._event("model_unavailable", model=model_id, reason=reason)

    def unload(self, explicit: bool = False) -> None:
        """Free the hardware. A model that was already running before secondpass came along
        is left as it was found, unless the user asked for the unload explicitly."""
        if self.engine is not None and self.engine.foreign and not explicit:
            self.log(f"leaving {self.current_id} loaded: it was already running before this job")
            return
        self._unload(force=True, explicit=explicit)

    def confirm_released(self) -> bool:
        """After an unload: check the hardware really is free, and record that for the last model."""
        try:
            self._wait_released()
        except EngineError as exc:
            self.log(f"after unloading: {exc}")
            return False
        return True

    # evidence -------------------------------------------------------------
    def _require_evidence(self, model, force: bool = False) -> None:
        """The loaded model must have passed verification with exactly this config."""
        mode = self.cfg.verification.mode
        if mode == "off" and not force:
            return
        state, why = self.evidence.status(model)
        if state == "valid" and not force:
            return
        if mode == "strict" and not force:
            reason = f"no evidence that {model.id} works with its current config: {why}. Run 'secondpass verify {model.id}'"
            self.mark_unavailable(model.id, reason)
            raise SwapError(reason)
        self.log(f"verifying {model.id}: {'requested' if force and state == 'valid' else why}")
        try:
            identity = self.engine.probe() if self.engine is not None else ("down", "")
        except EngineError:
            identity = ("down", "")
        passed, checks, warnings, measures = verify_model(model, self.cfg, identity)
        if not passed and self.engine is not None and self.engine.foreign and self._may_stop(self.engine):
            # It was started outside secondpass, possibly with other settings than the config.
            # Start it again the configured way and test it once more before giving up on it.
            self.log(f"{model.id} as found does not pass verification; restarting it with the configured launch command")
            self._load(model)
            passed, checks, warnings, measures = verify_model(model, self.cfg, ("serving", ""))
        if model.id in self._load_seconds:
            measures["load_seconds"] = self._load_seconds[model.id]
        self.evidence.record(model, passed, checks, warnings, measures)
        summary = {name: c["ok"] for name, c in checks.items()}
        self._event("verified", model=model.id, passed=passed, checks=summary, warnings=warnings)
        for warning in warnings:
            self.log(f"  warning: {warning}")
        if passed:
            self.log(f"{model.id} passed verification ({', '.join(summary)})")
            return
        failed = "; ".join(f"{name}: {c['detail']}" for name, c in checks.items() if not c["ok"])
        reason = f"failed verification: {failed}"
        self.log(f"{model.id} {reason}")
        self.mark_unavailable(model.id, reason)
        raise SwapError(f"{model.id} {reason}")

    # looking at what is already there -------------------------------------
    def snapshot(self) -> dict:
        """What is loaded and how full the hardware is. Changes nothing."""
        rel = self.cfg.release
        snap = {
            "loaded": self.current_id,
            "loaded_by": None,
            "found_serving": [],
            "address_in_use": {},
            "gpu_used_mb": None,
            "ram_available_mb": None,
            "notes": [],
        }
        if self.engine is not None:
            snap["loaded_by"] = "outside secondpass" if self.engine.foreign else "secondpass"
        if rel.gpu_query_cmd:
            snap["gpu_used_mb"], _ = self._query(rel.gpu_query_cmd, "GPU")
        snap["ram_available_mb"], _ = self._ram_available()
        for model in self.cfg.enabled_models():
            if model.id == self.current_id:
                continue
            try:
                state, detail = make_engine(model, self.cfg).probe()
            except EngineError as exc:
                state, detail = "down", str(exc)
            if state == "serving" and self.cfg.discovery.canary:
                try:
                    self._canary(model)
                except EngineError as exc:
                    state, detail = "other", f"it answers but failed the canary ({exc})"
            if state == "serving":
                snap["found_serving"].append(model.id)
            elif state == "other":
                snap["address_in_use"][model.id] = detail
                snap["notes"].append(
                    f"the address configured for {model.id} is in use by something else ({detail}); "
                    "secondpass will not use or stop it, and that model cannot start there until it is gone"
                )
        used = snap["gpu_used_mb"]
        if used and max(used) > rel.gpu_used_mb_max and not snap["loaded"] and not snap["found_serving"]:
            snap["notes"].append(
                f"the GPUs are in use (up to {max(used)} MB on one card) by something this config does not "
                f"describe; a model load will wait {rel.timeout_s:.0f}s for it to clear and then fail"
            )
        return snap

    def discover(self) -> dict:
        """Take stock before a run, and adopt a configured model that is already being served."""
        snap = self.snapshot()
        found = list(snap["found_serving"])
        self.strays = []
        if found and self.engine is None:
            scoper = self.cfg.routing.scoper
            keep = scoper if scoper in found else found[0]
            engine = make_engine(self.cfg.models[keep], self.cfg)
            engine.adopt_running()
            self.engine = engine
            self.state_file.write_text(json.dumps(engine.record()))
            found.remove(keep)
            snap["loaded"], snap["loaded_by"] = keep, "outside secondpass"
            self._event("adopted", model=keep)
        for model_id in found:
            stray = make_engine(self.cfg.models[model_id], self.cfg)
            stray.adopt_running()
            self.strays.append(stray)
        if found:
            fate = (
                "it will be stopped before the first switch to another model"
                if self.cfg.discovery.stop_adopted
                else "discovery.stop_adopted is false, so no other model can load until you stop it"
            )
            snap["notes"].append(f"also being served: {', '.join(found)}; {fate}")
        if snap["loaded"]:
            self.log(f"already loaded: {snap['loaded']} ({origin(snap['loaded_by'])}); it will be used first")
        else:
            self.log("nothing is loaded yet")
        if snap["gpu_used_mb"] is not None:
            self.log(f"GPU memory in use (MB): {snap['gpu_used_mb']}; RAM available (MB): {snap['ram_available_mb']}")
        for note in snap["notes"]:
            self.log(f"note: {note}")
        self._event("hardware", **snap)
        return snap

    # internals ------------------------------------------------------------
    def _event(self, kind: str, **detail) -> None:
        if self.store is not None and self.job_id:
            self.store.event(self.job_id, kind, **detail)

    def _adopt(self, cleanup: bool) -> None:
        """Pick up the engine recorded by an earlier run, or clean up what is left of it."""
        try:
            record = json.loads(self.state_file.read_text())
        except (OSError, ValueError):
            return
        model = self.cfg.models.get(record.get("model"))
        if model is None:
            if cleanup:
                self.log(f"a previous run left {record.get('model')!r} loaded, which is not in this config; stopping it")
                if not record.get("foreign"):
                    kill_pid(record.get("pid"), record.get("token", ""), 30, group=True)
                self.state_file.unlink(missing_ok=True)
            return
        try:
            engine = make_engine(model, self.cfg, record)
        except EngineError:
            if cleanup:
                self.state_file.unlink(missing_ok=True)
            return
        if engine.alive() is not False and engine.is_ready():
            self.engine = engine
            if cleanup:
                self.log(f"{model.id} is already loaded; reusing it")
            return
        if not cleanup:
            return
        try:
            engine.stop()
        except EngineError as exc:
            self.log(f"could not stop the stale engine for {model.id}: {exc}")
        self.state_file.unlink(missing_ok=True)

    def _healthy(self) -> bool:
        return self.engine is not None and self.engine.alive() is not False and self.engine.is_ready()

    def _may_stop(self, engine) -> bool:
        return not engine.foreign or self.cfg.discovery.stop_adopted

    def _unload(self, force: bool = False, explicit: bool = False) -> None:
        engine = self.engine
        if engine is None:
            return
        if not explicit and not self._may_stop(engine):
            if force:
                return  # leave it exactly as it is
            raise EngineError(
                f"{engine.model.id} was already running before secondpass started and discovery.stop_adopted "
                "is false, so it will not be stopped; stop it yourself to let another model load"
            )
        if engine.foreign:
            self.log(f"stopping {engine.model.id} (it was started outside secondpass) to free the hardware")
        self.engine = None
        try:
            engine.stop()
        except EngineError:
            if not force:
                raise
        finally:
            self.state_file.unlink(missing_ok=True)

    def _stop_strays(self) -> None:
        for stray in list(self.strays):
            if not self._may_stop(stray):
                raise EngineError(
                    f"{stray.model.id} is also loaded (started outside secondpass) and discovery.stop_adopted "
                    "is false; stop it yourself to let another model load"
                )
            self.log(f"stopping {stray.model.id}, which was also being served, to free the hardware")
            stray.stop()
            self.strays.remove(stray)

    def _start(self, model) -> None:
        engine = make_engine(model, self.cfg)
        self.engine = engine
        engine.start()
        self.state_file.write_text(json.dumps(engine.record()))
        deadline = time.time() + model.ready_timeout
        while True:
            if engine.alive() is False:
                raise EngineError(f"engine exited while loading. Last output:\n{engine.log_tail()}")
            if engine.is_ready():
                return
            if time.time() >= deadline:
                raise EngineError(f"not ready after {model.ready_timeout:.0f}s")
            time.sleep(min(self.cfg.run.poll_s, 1.0))

    def _canary(self, model) -> None:
        if not model.canary_prompt:
            return
        try:
            reply = client.chat(
                model,
                [{"role": "user", "content": model.canary_prompt}],
                temperature=0.0,
                max_tokens=model.canary_max_tokens,
            )
        except client.CallError as exc:
            raise EngineError(f"canary request failed: {exc}") from exc
        if not re.search(model.canary_expect, reply.text or ""):
            raise EngineError(f"canary answer did not match {model.canary_expect!r}: {reply.text[:200]!r}")

    def _query(self, cmd: list, what: str):
        try:
            out = subprocess.run([str(a) for a in cmd], capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as exc:
            return None, f"{what} query could not run: {exc}"
        if out.returncode != 0:
            return None, f"{what} query exited {out.returncode}: {out.stderr.strip()[:200]}"
        numbers = [int(float(x)) for x in re.findall(r"-?\d+(?:\.\d+)?", out.stdout)]
        if not numbers:
            return None, f"{what} query printed no numbers"
        return numbers, ""

    def _ram_available(self):
        rel = self.cfg.release
        if rel.ram_query_cmd:
            numbers, err = self._query(rel.ram_query_cmd, "RAM")
            return (numbers[0] if numbers else None), err
        try:
            with open("/proc/meminfo") as fh:
                match = re.search(r"MemAvailable:\s+(\d+) kB", fh.read())
            return (int(match.group(1)) // 1024 if match else None), "cannot read MemAvailable"
        except OSError:
            return None, "cannot read /proc/meminfo; set release.ram_query_cmd"

    def _skipped(self, problem: str) -> list:
        if self.cfg.release.strict:
            return [problem]
        if problem not in self._warned:
            self._warned.add(problem)
            self.log(f"warning: release check skipped: {problem}")
        return []

    def _release_problems(self) -> list:
        rel = self.cfg.release
        problems = []
        if rel.gpu_query_cmd:
            used, err = self._query(rel.gpu_query_cmd, "GPU")
            if used is None:
                problems += self._skipped(err)
            elif max(used) > rel.gpu_used_mb_max:
                problems.append(f"a GPU still has {max(used)} MB in use (limit {rel.gpu_used_mb_max})")
        if rel.ram_available_mb_min:
            free, err = self._ram_available()
            if free is None:
                problems += self._skipped(err)
            elif free < rel.ram_available_mb_min:
                problems.append(f"only {free} MB of RAM available (need {rel.ram_available_mb_min})")
        return problems

    def _wait_released(self) -> None:
        rel = self.cfg.release
        if rel.settle_s:
            time.sleep(rel.settle_s)
        deadline = time.time() + rel.timeout_s
        while True:
            problems = self._release_problems()
            if not problems:
                return
            if time.time() >= deadline:
                raise EngineError("hardware was not released: " + "; ".join(problems))
            time.sleep(self.cfg.run.poll_s)
