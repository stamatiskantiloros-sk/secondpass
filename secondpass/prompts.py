"""Prompt templates. Defaults live next to this file in prompts/; set [prompts] dir in the
config to override any of them with a file of the same name."""
from __future__ import annotations

from pathlib import Path
from string import Template

from .parse import FILE_FORMAT

_DEFAULT_DIR = Path(__file__).parent / "prompts"
NAMES = ("scope", "draft", "review", "revise", "fix")


def template(cfg, name: str) -> str:
    if cfg.prompts_dir:
        custom = Path(cfg.prompts_dir).expanduser() / f"{name}.md"
        if custom.is_file():
            return custom.read_text(encoding="utf-8")
    return (_DEFAULT_DIR / f"{name}.md").read_text(encoding="utf-8")


def render(cfg, name: str, **values) -> str:
    values.setdefault("file_format", FILE_FORMAT)
    return Template(template(cfg, name)).safe_substitute({k: str(v) for k, v in values.items()})
