"""Load and validate the rig configuration (TOML, standard library only)."""
from __future__ import annotations

import dataclasses
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

ENGINE_KINDS = ("process", "command", "http", "external")
API_DIALECTS = ("openai", "anthropic")
SEVERITIES = ("minor", "major", "blocker")
ROUTING_MODES = ("table", "scoper")
VERIFICATION_MODES = ("before_work", "on_load", "strict", "off")


class ConfigError(Exception):
    """The configuration is missing something or contradicts itself."""


def _build(cls, data: dict, where: str, **fixed):
    names = {f.name for f in dataclasses.fields(cls)}
    unknown = set(data) - names
    if unknown:
        raise ConfigError(f"{where}: unknown key(s) {sorted(unknown)}")
    try:
        return cls(**fixed, **data)
    except TypeError as exc:
        raise ConfigError(f"{where}: {exc}") from exc


@dataclass
class EngineCfg:
    name: str
    kind: str = "process"
    api: str = "openai"
    adapter: str = ""
    base_url: str = ""
    ready_path: str = "/models"
    ready_cmd: list = field(default_factory=list)
    loaded_url: str = ""
    loaded_cmd: list = field(default_factory=list)
    version_cmd: list = field(default_factory=list)
    load_request: dict = field(default_factory=dict)
    unload_request: dict = field(default_factory=dict)
    ready_timeout_s: float = 900.0
    stop_timeout_s: float = 60.0
    start_cmd: list = field(default_factory=list)
    stop_cmd: list = field(default_factory=list)
    env: dict = field(default_factory=dict)
    cwd: str = ""
    api_key_env: str = ""


@dataclass
class ModelCfg:
    id: str
    engine: EngineCfg
    family: str = ""
    api_model: str = ""
    scores: dict = field(default_factory=dict)
    review_scores: dict = field(default_factory=dict)
    context_tokens: int = 16384
    max_output_tokens: int = 4096
    args: list = field(default_factory=list)
    start_cmd: list = field(default_factory=list)
    stop_cmd: list = field(default_factory=list)
    env: dict = field(default_factory=dict)
    base_url: str = ""
    ready_timeout_s: float = 0.0
    fallback: str = ""
    enabled: bool = True
    stream: bool = True
    request_timeout_s: float = 3600.0
    stall_timeout_s: float = 900.0
    request_extra: dict = field(default_factory=dict)
    canary_prompt: str = "Reply with exactly one word: ready"
    canary_expect: str = "(?i)ready"
    canary_max_tokens: int = 512
    notes: str = ""

    @property
    def url(self) -> str:
        return (self.base_url or self.engine.base_url).rstrip("/")

    @property
    def ready_timeout(self) -> float:
        return self.ready_timeout_s or self.engine.ready_timeout_s

    def fill(self, value):
        """Substitute {id}, {api_model}, {port} and {base_url} in strings, lists and tables."""
        if isinstance(value, str):
            port = urlparse(self.url).port or ""
            subs = {
                "{id}": self.id,
                "{api_model}": self.api_model or self.id,
                "{port}": str(port),
                "{base_url}": self.url,
            }
            for key, sub in subs.items():
                value = value.replace(key, sub)
            return value
        if isinstance(value, list):
            return [self.fill(v) for v in value]
        if isinstance(value, dict):
            return {k: self.fill(v) for k, v in value.items()}
        return value

    @property
    def launch_cmd(self) -> list:
        if self.start_cmd:
            return [str(a) for a in self.fill(self.start_cmd)]
        if self.engine.start_cmd:
            return [str(a) for a in self.fill(list(self.engine.start_cmd) + list(self.args))]
        return []

    @property
    def halt_cmd(self) -> list:
        return [str(a) for a in self.fill(self.stop_cmd or self.engine.stop_cmd)]

    @property
    def launch_env(self) -> dict:
        return {str(k): str(v) for k, v in {**self.engine.env, **self.env}.items()}

    @property
    def api_key(self) -> str:
        name = self.engine.api_key_env
        return os.environ.get(name, "") if name else ""


@dataclass
class RunCfg:
    state_dir: str = "state"
    max_rounds: int = 2
    max_tasks: int = 12
    output_retries: int = 2
    swap_retries: int = 1
    fix_attempts: int = 1
    revise_threshold: str = "minor"
    check_timeout_s: float = 600.0
    unload_when_done: bool = True
    poll_s: float = 2.0


@dataclass
class ReleaseCfg:
    timeout_s: float = 120.0
    settle_s: float = 0.0
    gpu_query_cmd: list = field(default_factory=list)
    gpu_used_mb_max: int = 1024
    ram_query_cmd: list = field(default_factory=list)
    ram_available_mb_min: int = 0
    strict: bool = False


@dataclass
class RoutingCfg:
    scoper: str = ""
    task_types: list = field(default_factory=lambda: ["code", "writing", "analysis", "general"])
    default_type: str = "general"
    mode: str = "table"
    reuse_margin: float = 0.0
    prefer_loaded: bool = True
    allow_self_review: bool = False
    overrides: dict = field(default_factory=dict)


@dataclass
class DiscoveryCfg:
    enabled: bool = True
    canary: bool = True
    stop_adopted: bool = True


@dataclass
class VerificationCfg:
    mode: str = "before_work"
    max_age_days: float = 30.0
    context_probe: float = 0.6
    attempts: int = 2


@dataclass
class SamplingCfg:
    scope: float = 0.2
    draft: float = 0.4
    review: float = 0.2
    revise: float = 0.2


@dataclass
class Config:
    path: Path
    run: RunCfg
    release: ReleaseCfg
    routing: RoutingCfg
    sampling: SamplingCfg
    engines: dict
    models: dict
    checks: dict
    prompts_dir: str = ""
    discovery: DiscoveryCfg = field(default_factory=DiscoveryCfg)
    verification: VerificationCfg = field(default_factory=VerificationCfg)

    @property
    def state_dir(self) -> Path:
        return Path(self.run.state_dir).expanduser().resolve()

    def enabled_models(self) -> list:
        return [m for m in self.models.values() if m.enabled]


def load(path: str | os.PathLike) -> Config:
    path = Path(path)
    if not path.is_file():
        raise ConfigError(f"config file not found: {path}")
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: {exc}") from exc

    known = {"run", "release", "routing", "sampling", "discovery", "verification", "engines", "models", "checks", "prompts"}
    unknown = set(raw) - known
    if unknown:
        raise ConfigError(f"{path}: unknown section(s) {sorted(unknown)}")

    run = _build(RunCfg, raw.get("run", {}), "[run]")
    release = _build(ReleaseCfg, raw.get("release", {}), "[release]")
    routing = _build(RoutingCfg, raw.get("routing", {}), "[routing]")
    sampling = _build(SamplingCfg, raw.get("sampling", {}), "[sampling]")

    engines = {}
    for name, data in raw.get("engines", {}).items():
        engines[name] = _build(EngineCfg, dict(data), f"[engines.{name}]", name=name)

    models = {}
    for i, data in enumerate(raw.get("models", [])):
        data = dict(data)
        where = f"[[models]] #{i + 1} ({data.get('id', '?')})"
        engine_name = data.pop("engine", None)
        if engine_name not in engines:
            raise ConfigError(f"{where}: engine {engine_name!r} is not defined under [engines]")
        model = _build(ModelCfg, data, where, engine=engines[engine_name])
        if model.id in models:
            raise ConfigError(f"{where}: duplicate model id")
        models[model.id] = model

    cfg = Config(
        path=path.resolve(),
        run=run,
        release=release,
        routing=routing,
        sampling=sampling,
        engines=engines,
        models=models,
        checks=dict(raw.get("checks", {})),
        prompts_dir=str(raw.get("prompts", {}).get("dir", "")),
        discovery=_build(DiscoveryCfg, raw.get("discovery", {}), "[discovery]"),
        verification=_build(VerificationCfg, raw.get("verification", {}), "[verification]"),
    )
    _validate(cfg)
    return cfg


def _validate(cfg: Config) -> None:
    if not cfg.enabled_models():
        raise ConfigError("no enabled models: add at least one [[models]] entry")
    for engine in cfg.engines.values():
        if engine.kind not in ENGINE_KINDS:
            raise ConfigError(f"[engines.{engine.name}]: kind must be one of {ENGINE_KINDS}")
        if engine.api not in API_DIALECTS:
            raise ConfigError(f"[engines.{engine.name}]: api must be one of {API_DIALECTS}")
        if engine.adapter and ":" not in engine.adapter:
            raise ConfigError(f"[engines.{engine.name}]: adapter must look like 'package.module:ClassName'")
        if engine.kind == "http" and not engine.adapter and not engine.load_request.get("url"):
            raise ConfigError(f"[engines.{engine.name}]: kind 'http' needs load_request with a url")
    for model in cfg.models.values():
        where = f"model {model.id!r}"
        if not re.fullmatch(r"[A-Za-z0-9._-]+", model.id):
            raise ConfigError(f"{where}: id may only contain letters, digits, '.', '_' and '-'")
        if not model.url.startswith(("http://", "https://")):
            raise ConfigError(f"{where}: needs a base_url (on the model or its engine), e.g. http://127.0.0.1:8080/v1")
        if model.engine.kind in ("process", "command") and not model.engine.adapter and not model.launch_cmd:
            raise ConfigError(f"{where}: engine kind {model.engine.kind!r} needs a start_cmd on the model or its engine")
        if model.fallback and model.fallback not in cfg.models:
            raise ConfigError(f"{where}: fallback {model.fallback!r} is not a model id")
        if model.fallback == model.id:
            raise ConfigError(f"{where}: fallback points at itself")
        try:
            re.compile(model.canary_expect)
        except re.error as exc:
            raise ConfigError(f"{where}: canary_expect is not a valid regex: {exc}") from exc
    rt = cfg.routing
    if not rt.scoper:
        rt.scoper = cfg.enabled_models()[0].id
    if rt.scoper not in cfg.models:
        raise ConfigError(f"[routing] scoper {rt.scoper!r} is not a model id")
    if rt.mode not in ROUTING_MODES:
        raise ConfigError(f"[routing] mode must be one of {ROUTING_MODES}")
    if not rt.task_types:
        raise ConfigError("[routing] task_types must not be empty")
    if rt.default_type not in rt.task_types:
        rt.task_types.append(rt.default_type)
    for ttype, roles in rt.overrides.items():
        for role, mid in roles.items():
            if role not in ("author", "reviewer"):
                raise ConfigError(f"[routing.overrides.{ttype}]: unknown role {role!r}")
            if mid not in cfg.models:
                raise ConfigError(f"[routing.overrides.{ttype}] {role} {mid!r} is not a model id")
    if cfg.run.revise_threshold not in SEVERITIES:
        raise ConfigError(f"[run] revise_threshold must be one of {SEVERITIES}")
    if cfg.verification.mode not in VERIFICATION_MODES:
        raise ConfigError(f"[verification] mode must be one of {VERIFICATION_MODES}")
    if not 0 <= cfg.verification.context_probe <= 1:
        raise ConfigError("[verification] context_probe must be between 0 and 1 (0 turns the context check off)")
    if cfg.run.max_rounds < 1:
        raise ConfigError("[run] max_rounds must be at least 1")
    for key, cmds in cfg.checks.items():
        if not isinstance(cmds, list) or not all(isinstance(c, (str, list)) for c in cmds):
            raise ConfigError(f"[checks] {key} must be a list of commands (each a string or a list of arguments)")
