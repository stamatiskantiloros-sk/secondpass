"""Find the largest context a model can really run with on this hardware.

The context window is the one number that decides how much a model can read and write
in a single request, and the right value depends on the model, the engine, the quant and
how much memory the machine has. Instead of guessing a safe constant, secondpass measures
it once per launch config and hardware, and keeps the answer in state/tuned.json.

Two ways, depending on who decides the context:

  launch search   The launch command contains {context}. secondpass starts the engine
                  with different values and keeps the largest one that loads and still
                  recalls the start of a prompt filling most of the window.
  measurement     The engine picks its own context. secondpass asks the server what it
                  is (where the server says), then proves it with a recall test; if the
                  server does not say, it feeds longer and longer prompts until one fails.

"Recall test" means: a passphrase at the very start, filler up to the wanted length, and
a question about the passphrase at the end. A server that truncates, rejects or crashes
on the prompt fails it.
"""
from __future__ import annotations

import hashlib
import json
import time
from urllib.parse import urlparse

from . import client, parse
from .engines import run_cmd

FILLER = "Reference line {n:06d}: nothing on this line matters for the question at the end.\n"
CONTEXT_KEYS = ("n_ctx", "loaded_context_length", "max_model_len", "context_length", "num_ctx")
GENERAL_CHARS_PER_TOKEN = 3.5  # ceiling used for ordinary text and code, which tokenise denser than filler


def _filler(chars: int) -> str:
    lines = max(1, chars // len(FILLER.format(n=0)))
    return "".join(FILLER.format(n=n) for n in range(lines))


def calibrate(model) -> tuple:
    """(characters per token of the filler text, whether the server counted them for us)."""
    text = "# secondpass phase: verifytokens\n" + _filler(8000) + "\nReply with the single word: ok\n"
    try:
        reply = client.chat(
            model,
            [{"role": "user", "content": text}],
            temperature=0.0,
            max_tokens=64,
            stream=False,
            timeout=model.stall_timeout_s,
        )
    except client.CallError:
        return 4.0, False
    if reply.prompt_tokens and reply.prompt_tokens > 200:
        return len(text) / reply.prompt_tokens, True
    return 4.0, False


def recall(model, prompt_tokens: int, chars_per_token: float, phrase: str) -> tuple:
    """Can the model still repeat something from the very start of a prompt this long?"""
    head = f"# secondpass phase: verifycontext\nThe passphrase is {phrase}. Remember it.\n\n"
    tail = "\nWhat was the passphrase given at the very start of this message? Reply with the passphrase only.\n"
    text = head + _filler(max(0, int(prompt_tokens * chars_per_token) - len(head) - len(tail))) + tail
    try:
        reply = client.chat(model, [{"role": "user", "content": text}], temperature=0.0, max_tokens=1024)
    except client.CallError as exc:
        return False, " ".join(f"a {prompt_tokens}-token prompt was refused or broke the request: {exc}".split())[:260]
    answer = parse.strip_reasoning(reply.text)
    if phrase in answer:
        return True, f"recalled the start of a {prompt_tokens}-token prompt"
    return False, f"could not recall the start of a {prompt_tokens}-token prompt (answered {answer[:60]!r})"


def _dicts(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _dicts(value)
    elif isinstance(node, list):
        for item in node:
            yield from _dicts(item)


def reported_context(model):
    """The context size the server itself reports for this model, if it reports one."""
    engine = model.engine
    where = urlparse(model.url)
    root = f"{where.scheme}://{where.netloc}"
    explicit = bool(engine.context_url)
    urls = [model.fill(engine.context_url)] if explicit else [root + "/props", model.url + "/models"]
    wanted = {model.id.lower(), (model.api_model or model.id).lower()}
    for url in urls:
        text = client.http_get(url, client.auth_headers(model))
        if not text:
            continue
        try:
            data = json.loads(text)
        except ValueError:
            continue
        scopes = [
            d for d in _dicts(data)
            if any(isinstance(d.get(k), str) and d[k].lower() in wanted for k in ("id", "name", "model"))
        ]
        if not scopes and (explicit or url.endswith("/props")):
            scopes = [data]
        for scope in scopes:
            for key in CONTEXT_KEYS:
                for d in _dicts(scope):
                    value = d.get(key)
                    if isinstance(value, int) and not isinstance(value, bool) and value >= 1024:
                        return value
    return None


def output_reserve(model, cfg) -> int:
    """Tokens kept free for the answer when deciding how much input to paste into a prompt."""
    if isinstance(model.max_output_tokens, int):
        return min(model.max_output_tokens, int(model.context * 0.8))
    return int(model.context * cfg.run.output_share)


class Tuned:
    """state/tuned.json: the largest workable context per model, for one launch config and hardware."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.path = cfg.state_dir / "tuned.json"
        self._cache = {}

    def _output(self, key: str, cmd: list, env=None, cwd=None) -> str:
        if not cmd:
            return ""
        if key not in self._cache:
            code, out = run_cmd([str(a) for a in cmd], 30, env, cwd)
            self._cache[key] = out.strip() if code == 0 else f"command failed ({code})"
        return self._cache[key]

    def fingerprint(self, model) -> str:
        """Everything that can change how much context fits: how the engine is launched, its
        version, the bounds to search, and the hardware."""
        engine = model.engine
        basis = {
            "engine": [engine.name, engine.kind, engine.api, engine.adapter],
            "engine_version": self._output(f"v:{engine.name}", engine.version_cmd, engine.env, engine.cwd),
            "hardware": self._output("hw", self.cfg.tuning.hardware_cmd),
            "launch": [engine.start_cmd, model.args, model.start_cmd, engine.env, model.env, engine.load_request],
            "url": model.url,
            "api_model": model.api_model or model.id,
            "bounds": [model.context_max, model.context_min, model.context_step],
        }
        return hashlib.sha256(json.dumps(basis, sort_keys=True, default=str).encode()).hexdigest()[:16]

    def all(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}

    def get(self, model_id: str):
        return self.all().get(model_id)

    def valid(self, model):
        record = self.get(model.id)
        if record and record.get("fingerprint") == self.fingerprint(model):
            return record
        return None

    def apply(self, model) -> bool:
        """Set the model's working context. False means it still has to be measured."""
        if not model.auto_context:
            model.context = int(model.context_tokens)
            return True
        record = self.valid(model)
        if record is None:
            model.context = 0
            return False
        model.context = int(record["context_tokens"])
        model.filler_cpt = float(record.get("filler_chars_per_token") or 0)
        model.chars_per_token = min(GENERAL_CHARS_PER_TOKEN, model.filler_cpt or GENERAL_CHARS_PER_TOKEN)
        return True

    def record(self, model, context: int, source: str, cpt: float, exact: bool, trials: list) -> None:
        data = self.all()
        data[model.id] = {
            "fingerprint": self.fingerprint(model),
            "context_tokens": int(context),
            "source": source,
            "filler_chars_per_token": round(cpt, 3),
            "token_counts": "from the server" if exact else "estimated",
            "trials": trials,
            "tuned_at": time.time(),
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2))
        tmp.replace(self.path)


def apply_all(cfg) -> Tuned:
    tuned = Tuned(cfg)
    for model in cfg.models.values():
        tuned.apply(model)
    return tuned
