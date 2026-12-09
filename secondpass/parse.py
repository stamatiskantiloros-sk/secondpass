"""Turn raw model output into validated data: JSON values and marker-delimited files."""
from __future__ import annotations

import json
import re

FILE_FORMAT = """Write every file in full between markers, exactly like this:

<<<FILE relative/path.ext>>>
the complete file content
<<<END FILE>>>

After the files, add:

<<<NOTES>>>
short notes
<<<END NOTES>>>

Do not wrap file content in code fences. Do not write anything outside the markers."""

_FILE_RE = re.compile(r"^<<<FILE[ :]+(.+?)>>>[ \t]*\r?\n(.*?)\r?\n?^<<<END FILE>>>", re.S | re.M)
_NOTES_RE = re.compile(r"<<<NOTES>>>(.*?)(?:<<<END NOTES>>>|\Z)", re.S)
_TYPES = {
    "object": dict,
    "array": list,
    "string": str,
    "boolean": bool,
    "number": (int, float),
    "integer": int,
}


def strip_reasoning(text: str) -> str:
    """Drop <think> blocks that reasoning models put in front of the answer."""
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    if "</think>" in text:
        text = text.split("</think>", 1)[1]
    return text.strip()


def extract_json(text: str, kind: type = dict):
    """Find the first JSON value of the wanted kind in the text."""
    for match in re.finditer(r"```(?:json)?[ \t]*\n(.*?)```", text, re.S):
        try:
            value = json.loads(match.group(1))
        except ValueError:
            continue
        if isinstance(value, kind):
            return value
    decoder = json.JSONDecoder()
    opener = "{" if kind is dict else "["
    for pos, char in enumerate(text):
        if char != opener:
            continue
        try:
            value, _ = decoder.raw_decode(text[pos:])
        except ValueError:
            continue
        if isinstance(value, kind):
            return value
    raise ValueError("no JSON object found in the output" if kind is dict else "no JSON array found in the output")


def validate(value, schema: dict, path: str = "$") -> list:
    """Check a value against a small subset of JSON Schema. Returns a list of problems."""
    expected = schema.get("type")
    if expected:
        ok = isinstance(value, _TYPES[expected])
        if expected in ("number", "integer") and isinstance(value, bool):
            ok = False
        if not ok:
            return [f"{path}: expected {expected}"]
    errors = []
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: must be one of {schema['enum']}")
    if isinstance(value, str) and len(value.strip()) < schema.get("minLength", 0):
        errors.append(f"{path}: must not be empty")
    if isinstance(value, dict):
        for key in schema.get("required", []):
            if key not in value:
                errors.append(f"{path}: missing '{key}'")
        for key, sub in schema.get("properties", {}).items():
            if key in value:
                errors += validate(value[key], sub, f"{path}.{key}")
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            errors.append(f"{path}: needs at least {schema['minItems']} item(s)")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errors.append(f"{path}: at most {schema['maxItems']} item(s) allowed")
        if "items" in schema:
            for i, item in enumerate(value):
                errors += validate(item, schema["items"], f"{path}[{i}]")
    return errors


def safe_relpath(path: str) -> str:
    """Normalise a model-supplied path and refuse anything that could leave the workspace."""
    cleaned = str(path).strip().strip("`'\"").replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned or len(cleaned) > 200:
        raise ValueError(f"bad file path {path!r}")
    if cleaned.startswith(("/", "~")) or re.match(r"^[A-Za-z]:", cleaned):
        raise ValueError(f"file path must be relative: {path!r}")
    parts = cleaned.split("/")
    if any(part in ("", ".", "..") for part in parts) or parts[0] == ".git":
        raise ValueError(f"file path not allowed: {path!r}")
    return cleaned


def _unfence(path: str, content: str) -> str:
    if path.lower().endswith((".md", ".markdown")):
        return content
    lines = content.split("\n")
    if len(lines) >= 2 and lines[0].startswith("```") and lines[-1].strip() == "```":
        return "\n".join(lines[1:-1])
    return content


def parse_files(text: str, required: bool = True) -> tuple:
    """Read <<<FILE path>>> ... <<<END FILE>>> blocks. Returns ({path: content}, notes)."""
    headers = len(re.findall(r"^<<<FILE[ :]", text, re.M))
    files = {}
    for match in _FILE_RE.finditer(text):
        path = safe_relpath(match.group(1))
        content = _unfence(path, match.group(2).replace("\r\n", "\n"))
        files[path] = content if content.endswith("\n") or not content else content + "\n"
    if headers > len(files):
        raise ValueError("a <<<FILE ...>>> block was not closed with <<<END FILE>>> (or the same path was sent twice)")
    if required and not files:
        raise ValueError("no <<<FILE path>>> ... <<<END FILE>>> blocks found")
    notes = _NOTES_RE.search(text)
    return files, (notes.group(1).strip() if notes else "")


def files_block(files: dict) -> str:
    """Render files in the same marker format the models are asked to produce."""
    if not files:
        return "(none)"
    return "\n\n".join(
        f"<<<FILE {path}>>>\n{content.rstrip(chr(10))}\n<<<END FILE>>>" for path, content in files.items()
    )
