"""Deterministic checks (compilers, linters, tests). Commands come from the config or the
command line only, never from model output."""
from __future__ import annotations

import os
import re
import shlex
import subprocess
from pathlib import Path

_PLACEHOLDER = re.compile(r"^\{files(?::([^}]+))?\}$")
_INLINE = re.compile(r"\{files(?::([^}]+))?\}")


def _select(files: list, suffix) -> list:
    return [f for f in files if not suffix or f.endswith(suffix)]


def expand(cmd, files: list):
    """Fill {files} / {files:.ext} with the task's files. None means: nothing to run on."""
    if isinstance(cmd, str):
        skip = False

        def sub(match):
            nonlocal skip
            chosen = _select(files, match.group(1))
            if not chosen:
                skip = True
            return " ".join(shlex.quote(f) for f in chosen)

        out = _INLINE.sub(sub, cmd)
        return None if skip else out
    out = []
    for arg in cmd:
        match = _PLACEHOLDER.match(str(arg))
        if not match:
            out.append(str(arg))
            continue
        chosen = _select(files, match.group(1))
        if not chosen:
            return None
        out.extend(chosen)
    return out


def run_checks(cmds: list, cwd: Path, files: list, timeout: float) -> tuple:
    """Run each command in cwd. Returns (all passed, report text)."""
    ok, lines = True, []
    for raw in cmds:
        cmd = expand(raw, files)
        if cmd is None:
            continue
        shown = cmd if isinstance(cmd, str) else " ".join(shlex.quote(c) for c in cmd)
        try:
            out = subprocess.run(
                cmd,
                shell=isinstance(cmd, str),
                cwd=str(cwd),
                capture_output=True,
                text=True,
                timeout=timeout,
                stdin=subprocess.DEVNULL,
                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            )
            code, text = out.returncode, (out.stdout + out.stderr)
        except subprocess.TimeoutExpired:
            code, text = 124, f"timed out after {timeout:.0f}s"
        except OSError as exc:
            code, text = 127, str(exc)
        if code != 0:
            ok = False
        text = text.strip()
        if len(text) > 3000:
            text = "[...]\n" + text[-3000:]
        lines.append(f"$ {shown}\nexit code {code}" + (f"\n{text}" if text else ""))
    return ok, "\n\n".join(lines)
