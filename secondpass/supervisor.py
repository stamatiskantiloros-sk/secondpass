"""Keeps exactly one model loaded and makes every switch verifiable.

A switch is: stop the old engine, confirm the hardware was actually released, start the
new engine, wait until it answers, then send a canary prompt with a known answer. Any
failure is retried a bounded number of times; after that the model is marked unavailable
for this run and the pipeline routes around it.
"""
from __future__ import annotations

import json
import re
import subprocess
import time

from . import client
from .engines import EngineError, kill_group, make_engine


class SwapError(Exception):
    """A model could not be brought up (or kept up) after all retries."""


class Supervisor:
    def __init__(self, cfg, store=None, job_id=None, log=print):
        self.cfg = cfg
        self.store = store
        self.job_id = job_id
        self.log = log
        self.state_file = cfg.state_dir / "engine.json"
        self.engine = None
        self.unavailable = {}  # model id -> reason
        self.loads = 0
        self._warned = set()
        cfg.state_dir.mkdir(parents=True, exist_ok=True)
        self._adopt()

    @property
    def current_id(self):
        return self.engine.model.id if self.engine else None

    # public ---------------------------------------------------------------
    def ensure(self, model_id: str):
        """Make model_id the loaded model. Returns its config or raises SwapError."""
        model = self.cfg.models[model_id]
        if model_id in self.unavailable:
            raise SwapError(f"{model_id} is unavailable: {self.unavailable[model_id]}")
        if self.current_id == model_id:
            if self._healthy():
                return model
            self.log(f"{model_id} is loaded but not answering; reloading it")
        last = None
        for attempt in range(1, 2 + self.cfg.run.swap_retries):
            started = time.time()
            try:
                self._unload()
                if model.engine.kind != "external":
                    self._wait_released()
                self.log(f"loading {model_id} (attempt {attempt})")
                self._start(model)
                self._canary(model)
            except EngineError as exc:
                last = exc
                self.log(f"loading {model_id} failed: {exc}")
                self._event("load_failed", model=model_id, attempt=attempt, error=str(exc))
                self._unload(force=True)
                continue
            self.loads += 1
            seconds = round(time.time() - started, 1)
            self.log(f"{model_id} is ready ({seconds}s)")
            self._event("load_ok", model=model_id, attempt=attempt, seconds=seconds)
            return model
        self.mark_unavailable(model_id, str(last))
        raise SwapError(f"{model_id}: {last}")

    def recover(self, model_id: str):
        """After a failed call: keep the engine if it is healthy, otherwise reload it."""
        if self.current_id == model_id and self._healthy():
            return self.cfg.models[model_id]
        self._unload(force=True)
        return self.ensure(model_id)

    def mark_unavailable(self, model_id: str, reason: str) -> None:
        self.unavailable[model_id] = reason
        self._event("model_unavailable", model=model_id, reason=reason)

    def unload(self) -> None:
        self._unload(force=True)

    # internals ------------------------------------------------------------
    def _event(self, kind: str, **detail) -> None:
        if self.store is not None and self.job_id:
            self.store.event(self.job_id, kind, **detail)

    def _adopt(self) -> None:
        """Pick up an engine left running by an earlier run, or clean up what is left of it."""
        try:
            record = json.loads(self.state_file.read_text())
        except (OSError, ValueError):
            return
        model = self.cfg.models.get(record.get("model"))
        if model is None:
            self.log(f"a previous run left {record.get('model')!r} loaded, which is not in this config; stopping it")
            kill_group(record.get("pid"), record.get("token", ""), 30)
            self.state_file.unlink(missing_ok=True)
            return
        try:
            engine = make_engine(model, self.cfg, record)
        except EngineError:
            self.state_file.unlink(missing_ok=True)
            return
        if engine.alive() is not False and engine.is_ready():
            self.engine = engine
            self.log(f"{model.id} is already loaded; reusing it")
            return
        try:
            engine.stop()
        except EngineError as exc:
            self.log(f"could not stop the stale engine for {model.id}: {exc}")
        self.state_file.unlink(missing_ok=True)

    def _healthy(self) -> bool:
        return self.engine is not None and self.engine.alive() is not False and self.engine.is_ready()

    def _unload(self, force: bool = False) -> None:
        engine, self.engine = self.engine, None
        if engine is None:
            return
        try:
            engine.stop()
        except EngineError:
            if not force:
                raise
        finally:
            self.state_file.unlink(missing_ok=True)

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
            free, err = None, ""
            if rel.ram_query_cmd:
                numbers, err = self._query(rel.ram_query_cmd, "RAM")
                free = numbers[0] if numbers else None
            else:
                try:
                    with open("/proc/meminfo") as fh:
                        match = re.search(r"MemAvailable:\s+(\d+) kB", fh.read())
                    free = int(match.group(1)) // 1024 if match else None
                except OSError:
                    free = None
                err = "cannot read /proc/meminfo; set release.ram_query_cmd"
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
