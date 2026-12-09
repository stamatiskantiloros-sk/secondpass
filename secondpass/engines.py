"""Engine adapters.

The orchestrator knows nothing about any particular inference engine. It only calls four
things on an adapter: start(), is_ready(), alive() and stop(). Which adapter a model gets
is decided by its engine's `kind` in the config, or by `adapter = "module:Class"` for a
custom one (see examples/custom_adapter.py).

  process   the orchestrator spawns the server and owns the process
  command   start/stop commands that return (systemd, docker, ssh to another box)
  http      a long-running server that loads/unloads models through its own HTTP API
  external  an endpoint that is simply there (a swap proxy, a remote API); no lifecycle
"""
from __future__ import annotations

import http.client
import importlib
import json
import os
import signal
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import client


class EngineError(Exception):
    """An engine could not be started, verified or stopped."""


def ps_token(pid: int) -> str:
    """Start time of a pid as ps reports it. Tells a recorded process from a recycled pid."""
    try:
        out = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, timeout=10
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout.strip()


def run_cmd(cmd: list, timeout: float, env: dict | None = None, cwd: str | None = None) -> tuple:
    try:
        out = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env={**os.environ, **(env or {})},
            cwd=cwd or None,
        )
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout:.0f}s"
    except OSError as exc:
        return 127, str(exc)
    return out.returncode, (out.stdout + out.stderr)[-2000:]


def kill_group(pid: int, token: str, grace: float) -> bool:
    """Stop the process group led by pid, if it is still the process we recorded."""
    if not pid or not token or ps_token(pid) != token:
        return True
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 10.0)):
        try:
            os.killpg(pid, sig)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        deadline = time.time() + wait
        while time.time() < deadline:
            if ps_token(pid) != token:
                return True
            time.sleep(0.2)
    return ps_token(pid) != token


class Engine:
    """Base adapter. Subclass this for an engine the built-in kinds do not cover."""

    def __init__(self, model, cfg, record: dict | None = None):
        self.model = model
        self.cfg = cfg
        record = record or {}
        self.pid = record.get("pid")
        self.token = record.get("token", "")
        self.log_path = record.get("log", "")

    def start(self) -> None:
        """Begin loading the model. May return before it is ready."""

    def stop(self) -> None:
        """Unload the model and free its memory. Must be safe to call twice."""

    def alive(self):
        """True/False if the adapter can tell whether the engine is running, else None."""
        return None

    def is_ready(self) -> bool:
        engine = self.model.engine
        if engine.ready_cmd:
            code, _ = run_cmd([str(a) for a in self.model.fill(engine.ready_cmd)], 30, self.model.launch_env)
            return code == 0
        return client.http_ok(self.model.url + engine.ready_path, client.auth_headers(self.model))

    def record(self) -> dict:
        return {
            "model": self.model.id,
            "kind": self.model.engine.kind,
            "pid": self.pid,
            "token": self.token,
            "log": str(self.log_path),
            "started": time.time(),
        }

    def log_tail(self, chars: int = 1200) -> str:
        try:
            return Path(self.log_path).read_text(errors="replace")[-chars:] if self.log_path else ""
        except OSError:
            return ""


class ProcessEngine(Engine):
    """The orchestrator starts the server as a child process in its own process group."""

    def __init__(self, model, cfg, record=None):
        super().__init__(model, cfg, record)
        self.proc = None

    def start(self) -> None:
        cmd = self.model.launch_cmd
        logs = cfg_logs(self.cfg)
        self.log_path = logs / f"{self.model.id}-{time.strftime('%Y%m%d-%H%M%S')}.log"
        try:
            with open(self.log_path, "ab") as sink:
                self.proc = subprocess.Popen(
                    cmd,
                    stdout=sink,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    env={**os.environ, **self.model.launch_env},
                    cwd=self.model.engine.cwd or None,
                    start_new_session=True,
                )
        except OSError as exc:
            raise EngineError(f"cannot run {cmd[0]!r}: {exc}") from exc
        self.pid = self.proc.pid
        self.token = ps_token(self.pid)

    def alive(self):
        if self.proc is not None:
            return self.proc.poll() is None
        return bool(self.pid and self.token and ps_token(self.pid) == self.token)

    def stop(self) -> None:
        halt = self.model.halt_cmd
        if halt:
            run_cmd(halt, self.model.engine.stop_timeout_s, self.model.launch_env, self.model.engine.cwd)
        if self.proc is not None:
            if self.proc.poll() is None:
                self._signal(signal.SIGTERM)
                try:
                    self.proc.wait(self.model.engine.stop_timeout_s)
                except subprocess.TimeoutExpired:
                    self._signal(signal.SIGKILL)
                    try:
                        self.proc.wait(10)
                    except subprocess.TimeoutExpired as exc:
                        raise EngineError(f"engine pid {self.pid} did not exit") from exc
            self._signal(signal.SIGKILL)  # anything the server left behind in its group
            return
        if not kill_group(self.pid, self.token, self.model.engine.stop_timeout_s):
            raise EngineError(f"engine pid {self.pid} did not exit")

    def _signal(self, sig) -> None:
        try:
            os.killpg(self.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass


class CommandEngine(Engine):
    """Start and stop commands that return when done: systemctl, docker, ssh to the GPU box."""

    def start(self) -> None:
        engine = self.model.engine
        code, out = run_cmd(self.model.launch_cmd, self.model.ready_timeout, self.model.launch_env, engine.cwd)
        if code != 0:
            raise EngineError(f"start command exited {code}: {out.strip()[-500:]}")

    def stop(self) -> None:
        engine = self.model.engine
        halt = self.model.halt_cmd
        if not halt:
            return
        code, out = run_cmd(halt, engine.stop_timeout_s, self.model.launch_env, engine.cwd)
        if code != 0:
            raise EngineError(f"stop command exited {code}: {out.strip()[-500:]}")


class HttpEngine(Engine):
    """A server that stays up and loads or unloads models through its own HTTP API."""

    def _send(self, spec: dict, what: str) -> None:
        if not spec.get("url"):
            return
        spec = self.model.fill(spec)
        data = json.dumps(spec["body"]).encode("utf-8") if "body" in spec else None
        req = urllib.request.Request(
            spec["url"],
            data=data,
            method=spec.get("method", "POST"),
            headers={**client.auth_headers(self.model), "Content-Type": "application/json"},
        )
        try:
            with client.OPENER.open(req, timeout=float(spec.get("timeout_s", self.model.ready_timeout))) as resp:
                resp.read()
        except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
            raise EngineError(f"{what} request to {spec['url']} failed: {exc}") from exc

    def start(self) -> None:
        self._send(self.model.engine.load_request, "load")

    def stop(self) -> None:
        self._send(self.model.engine.unload_request, "unload")


class ExternalEngine(Engine):
    """Nothing to manage: the endpoint decides for itself what is loaded."""


BUILTIN = {
    "process": ProcessEngine,
    "command": CommandEngine,
    "http": HttpEngine,
    "external": ExternalEngine,
}


def cfg_logs(cfg) -> Path:
    logs = cfg.state_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    return logs


def make_engine(model, cfg, record: dict | None = None) -> Engine:
    spec = model.engine.adapter
    if spec:
        module_name, _, class_name = spec.partition(":")
        try:
            cls = getattr(importlib.import_module(module_name), class_name)
        except (ImportError, AttributeError) as exc:
            raise EngineError(f"cannot load adapter {spec!r}: {exc}") from exc
    else:
        cls = BUILTIN[model.engine.kind]
    return cls(model, cfg, record)
