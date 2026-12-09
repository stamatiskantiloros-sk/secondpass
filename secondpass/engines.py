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
from urllib.parse import urlparse

from . import client


class EngineError(Exception):
    """An engine could not be started, verified or stopped."""


def ps_token(pid: int) -> str:
    """Start time of a pid as ps reports it. Tells a recorded process from a recycled pid.
    Empty when the process is gone, including one that has exited but not been reaped."""
    try:
        out = subprocess.run(
            ["ps", "-o", "stat=,lstart=", "-p", str(pid)], capture_output=True, text=True, timeout=10
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    state, _, started = out.stdout.strip().partition(" ")
    return "" if state.startswith("Z") else started.strip()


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


def kill_pid(pid, token: str, grace: float, group: bool = False) -> bool:
    """Stop a recorded process, if it is still the same process. group=True signals the
    whole process group (only for engines secondpass started itself, which lead their own
    group); a process someone else started is signalled alone."""
    if not pid or not token or ps_token(pid) != token:
        return True
    send = os.killpg if group else os.kill
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 10.0)):
        try:
            send(pid, sig)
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


def pid_on_port(port: int):
    """Pid of the process listening on a local TCP port, or None if it cannot be found."""
    pids = set()
    try:  # Linux: match the listening socket's inode to an open file descriptor
        inodes = set()
        for table in ("/proc/net/tcp", "/proc/net/tcp6"):
            try:
                with open(table) as fh:
                    rows = fh.read().splitlines()[1:]
            except OSError:
                continue
            for row in rows:
                cols = row.split()
                if len(cols) > 9 and cols[3] == "0A" and int(cols[1].rsplit(":", 1)[1], 16) == port:
                    inodes.add(cols[9])
        for entry in os.listdir("/proc") if inodes else []:
            if not entry.isdigit():
                continue
            try:
                for fd in os.listdir(f"/proc/{entry}/fd"):
                    try:
                        target = os.readlink(f"/proc/{entry}/fd/{fd}")
                    except OSError:
                        continue
                    if target.startswith("socket:[") and target[8:-1] in inodes:
                        pids.add(int(entry))
                        break
            except OSError:
                continue
    except (OSError, ValueError):
        pass
    if not pids:  # macOS and anything else with lsof
        code, out = run_cmd(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"], 10)
        if code == 0:
            pids = {int(x) for x in out.split() if x.isdigit()}
    return min(pids) if pids else None


def listed_names(text: str) -> list:
    """Model names in a JSON listing (OpenAI /models, Ollama /api/ps and similar shapes)."""
    try:
        data = json.loads(text)
    except ValueError:
        return []
    names = []

    def walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key in ("id", "name", "model") and isinstance(value, str):
                    names.append(value)
                else:
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(data)
    return names


class Engine:
    """Base adapter. Subclass this for an engine the built-in kinds do not cover."""

    def __init__(self, model, cfg, record: dict | None = None):
        self.model = model
        self.cfg = cfg
        record = record or {}
        self.pid = record.get("pid")
        self.token = record.get("token", "")
        self.log_path = record.get("log", "")
        self.foreign = bool(record.get("foreign"))  # serving before secondpass came along

    def probe(self) -> tuple:
        """Is this model being served right now, whoever started it? Returns (state, detail):
        "serving", "other" (its address answers, but for a different model) or "down".

        loaded_cmd: exit code 0 means this model is loaded.
        loaded_url: a JSON listing of what is loaded; the model's name must be in it.
        Neither: for kind "process" (one server per model) the model's own address is asked.
        Shared servers list every model they could serve, so they need one of the two above.
        """
        engine, model = self.model.engine, self.model
        if engine.loaded_cmd:
            code, _ = run_cmd([str(a) for a in model.fill(engine.loaded_cmd)], 30, model.launch_env)
            return ("serving", "") if code == 0 else ("down", "")
        explicit = bool(engine.loaded_url)
        if not explicit and engine.kind != "process":
            return "down", ""
        url = model.fill(engine.loaded_url) if explicit else model.url + engine.ready_path
        text = client.http_get(url, client.auth_headers(model))
        if text is None:
            return "down", ""
        wanted = {model.id.lower(), (model.api_model or model.id).lower()}
        names = listed_names(text)
        if any(n.lower() in wanted or Path(n).stem.lower() in wanted for n in names):
            return "serving", ""
        if explicit:
            hit = not names and any(w in text.lower() for w in wanted)
            return ("serving", "") if hit else ("down", "")
        if not names:
            shared = [m.id for m in self.cfg.enabled_models() if m.id != model.id and m.url == model.url]
            if shared:
                return "other", "the server does not say which model it holds"
            return "serving", ""
        return "other", "it reports " + ", ".join(names[:5])

    def adopt_running(self) -> None:
        """Take over a model that is already being served by something secondpass did not start."""
        self.foreign = True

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
            "foreign": self.foreign,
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

    def adopt_running(self) -> None:
        self.foreign = True
        where = urlparse(self.model.url)
        if where.hostname in ("127.0.0.1", "localhost", "::1") and where.port:
            self.pid = pid_on_port(where.port)
            self.token = ps_token(self.pid) if self.pid else ""

    def start(self) -> None:
        self.foreign = False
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
        if self.foreign and not self.pid:
            return None  # someone else's process that could not be identified: go by readiness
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
        if self.foreign and not self.pid:
            if halt:
                return
            raise EngineError(
                f"{self.model.id} was started outside secondpass and its process could not be identified; "
                "stop it yourself or give its engine a stop_cmd"
            )
        if not kill_pid(self.pid, self.token, self.model.engine.stop_timeout_s, group=not self.foreign):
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
