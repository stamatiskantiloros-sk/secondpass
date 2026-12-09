"""Evidence that a model and its config actually work.

A model is not given real work on trust. It has to pass a short verification while it is
loaded, and the result is kept in state/evidence.json together with a fingerprint of the
exact config it was tested with. Change the launch command, the context size, the engine
version, or anything else in that fingerprint, and the evidence no longer counts.

The checks exercise what the pipeline depends on, nothing engine-specific:

  identity  the server reports the model the config says it should be serving
  json      it returns a small JSON object exactly as asked (plans and reviews are JSON)
  files     it returns a file in the marker format (all drafts and fixes use it)
  context   it can still recall the start of a prompt about as long as the configured
            context, so a server launched with a smaller window is caught, not trusted
"""
from __future__ import annotations

import hashlib
import json
import secrets
import time

from . import client, parse
from .engines import run_cmd

PROBE_LINE = "Reference line {n:05d}: nothing on this line matters for the question at the end.\n"


def _ask(model, text: str) -> str:
    reply = client.chat(model, [{"role": "user", "content": text}], temperature=0.0)
    if reply.finish_reason == "length":
        raise ValueError("the answer was cut off at the token limit")
    return parse.strip_reasoning(reply.text), reply


def check_json(model) -> str:
    token = secrets.token_hex(4)
    text = (
        "# secondpass phase: verifyjson\n"
        "Return only this JSON object, with no other text before or after it:\n"
        f'{{"ok": true, "token": "{token}"}}\n'
    )
    answer, _ = _ask(model, text)
    value = parse.extract_json(answer, dict)
    if value.get("ok") is not True or value.get("token") != token:
        raise ValueError(f"expected ok=true and token={token}, got {json.dumps(value)[:200]}")
    return "returned the requested JSON object"


def check_files(model) -> tuple:
    token = secrets.token_hex(4)
    path = f"check/{token}.txt"
    text = (
        "# secondpass phase: verifyfiles\n"
        f"Create one file named {path} whose only content is the line: {token}\n\n"
        f"{parse.FILE_FORMAT}\n"
    )
    answer, reply = _ask(model, text)
    files, _ = parse.parse_files(answer)
    if path not in files:
        raise ValueError(f"expected a file named {path}, got {sorted(files)}")
    if token not in files[path]:
        raise ValueError(f"the file does not contain {token}")
    speed = round(len(reply.text) / reply.seconds, 1) if reply.seconds > 0.5 else None
    return "returned a file in the marker format", speed


def check_context(model, fraction: float) -> str:
    """Fill roughly `fraction` of the configured context and ask for something from the very start."""
    passphrase = f"{secrets.choice(['PLUM', 'IRIS', 'OPAL', 'ELMS', 'KITE'])}-{secrets.randbelow(9000) + 1000}"
    budget = int((model.context_tokens - 600) * fraction * 3)  # about 3 characters per token, on the safe side
    lines = max(1, budget // len(PROBE_LINE.format(n=0)))
    text = (
        "# secondpass phase: verifycontext\n"
        f"The passphrase is {passphrase}. Remember it.\n\n"
        + "".join(PROBE_LINE.format(n=n) for n in range(lines))
        + "\nWhat was the passphrase given at the very start of this message? Reply with the passphrase only.\n"
    )
    answer, _ = _ask(model, text)
    if passphrase not in answer:
        raise ValueError(
            f"it could not recall the start of a {len(text)}-character prompt (answered {answer[:80]!r}); "
            f"the server's context window is probably smaller than context_tokens = {model.context_tokens}"
        )
    return f"recalled the start of a {len(text)}-character prompt"


def verify_model(model, cfg, identity: tuple) -> tuple:
    """Run every check against the loaded model. Returns (passed, checks, warnings, measures)."""
    settings = cfg.verification
    checks, warnings, measures = {}, [], {}

    state, detail = identity
    if state == "other":
        warnings.append(f"identity: the server at {model.url} does not list this model ({detail}); check api_model")
    checks["identity"] = {"ok": True, "detail": {"serving": "the server lists this model", "other": "not confirmed, see warning"}.get(state, "this engine cannot be asked what it holds")}

    def run(name, fn):
        last = None
        for _ in range(max(1, settings.attempts)):
            started = time.time()
            try:
                result = fn()
            except (ValueError, client.CallError) as exc:
                last = str(exc)
                continue
            detail = result[0] if isinstance(result, tuple) else result
            if isinstance(result, tuple) and result[1]:
                measures["chars_per_s"] = result[1]
            checks[name] = {"ok": True, "detail": detail, "seconds": round(time.time() - started, 1)}
            return
        checks[name] = {"ok": False, "detail": last, "seconds": round(time.time() - started, 1)}

    run("json", lambda: check_json(model))
    run("files", lambda: check_files(model))
    if settings.context_probe > 0:
        run("context", lambda: check_context(model, min(settings.context_probe, 0.9)))
    speed = measures.get("chars_per_s")
    if speed:
        worst = model.max_output_tokens * 4 / speed
        if worst > model.request_timeout_s:
            warnings.append(
                f"speed: at about {speed:g} characters/s a full {model.max_output_tokens}-token answer takes "
                f"about {worst:.0f}s, longer than request_timeout_s = {model.request_timeout_s:.0f}"
            )
    passed = all(c["ok"] for c in checks.values())
    return passed, checks, warnings, measures


class Evidence:
    """state/evidence.json: the last verification result per model, shared by all jobs."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.path = cfg.state_dir / "evidence.json"
        self._versions = {}

    def _version(self, engine) -> str:
        if not engine.version_cmd:
            return ""
        if engine.name not in self._versions:
            code, out = run_cmd([str(a) for a in engine.version_cmd], 30, engine.env, engine.cwd)
            self._versions[engine.name] = out.strip() if code == 0 else f"version command failed ({code})"
        return self._versions[engine.name]

    def fingerprint(self, model) -> str:
        engine = model.engine
        basis = {
            "engine": [engine.name, engine.kind, engine.api, engine.adapter, engine.ready_path],
            "engine_version": self._version(engine),
            "requests": model.fill([engine.ready_cmd, engine.load_request, engine.unload_request]),
            "url": model.url,
            "launch": model.launch_cmd,
            "halt": model.halt_cmd,
            "env": model.launch_env,
            "api_model": model.api_model or model.id,
            "context_tokens": model.context_tokens,
            "max_output_tokens": model.max_output_tokens,
            "stream": model.stream,
            "request_extra": model.request_extra,
            "canary": [model.canary_prompt, model.canary_expect],
            "context_probe": self.cfg.verification.context_probe,
        }
        return hashlib.sha256(json.dumps(basis, sort_keys=True, default=str).encode()).hexdigest()[:16]

    def all(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}

    def get(self, model_id: str):
        return self.all().get(model_id)

    def status(self, model) -> tuple:
        """("valid" | "missing" | "failed" | "stale" | "expired", explanation)"""
        record = self.get(model.id)
        if record is None:
            return "missing", "it has never been verified"
        if record.get("fingerprint") != self.fingerprint(model):
            return "stale", "its config or engine version changed since it was verified"
        if not record.get("passed"):
            failed = [f"{name}: {c['detail']}" for name, c in record["checks"].items() if not c["ok"]]
            return "failed", "its last verification failed (" + "; ".join(failed)[:300] + ")"
        max_age = self.cfg.verification.max_age_days
        if max_age and time.time() - record["verified_at"] > max_age * 86400:
            return "expired", f"its evidence is older than {max_age} days"
        return "valid", time.strftime("verified %Y-%m-%d %H:%M", time.localtime(record["verified_at"]))

    def valid(self, model) -> bool:
        return self.status(model)[0] == "valid"

    def _save(self, model_id: str, record: dict) -> None:
        data = self.all()
        data[model_id] = record
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2))
        tmp.replace(self.path)

    def record(self, model, passed: bool, checks: dict, warnings: list, measures: dict) -> dict:
        record = {
            "fingerprint": self.fingerprint(model),
            "verified_at": time.time(),
            "passed": passed,
            "checks": checks,
            "warnings": warnings,
            **measures,
        }
        self._save(model.id, record)
        return record

    def note_release(self, model_id: str) -> None:
        """The hardware was confirmed free after this model was stopped."""
        record = self.get(model_id)
        if record is not None:
            record["released_at"] = time.time()
            self._save(model_id, record)
