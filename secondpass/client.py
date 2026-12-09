"""Minimal chat client (urllib) for OpenAI-style and Anthropic-style endpoints.

Responses are streamed by default so a stalled engine is noticed after stall_timeout_s
instead of after the whole request timeout.
"""
from __future__ import annotations

import http.client
import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

# Local engines must never be reached through an HTTP proxy.
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class CallError(Exception):
    """The request did not produce a usable response. retryable means the engine may be at fault."""

    def __init__(self, message: str, retryable: bool = True, status: int = 0):
        super().__init__(message)
        self.retryable = retryable
        self.status = status


@dataclass
class Reply:
    text: str
    finish_reason: str | None
    seconds: float
    prompt_tokens: int | None = None


def auth_headers(model) -> dict:
    key = model.api_key
    if model.engine.api == "anthropic":
        headers = {"anthropic-version": "2023-06-01"}
        if key:
            headers["x-api-key"] = key
        return headers
    return {"Authorization": f"Bearer {key}"} if key else {}


def http_ok(url: str, headers: dict | None = None, timeout: float = 5.0) -> bool:
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with OPENER.open(req, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError):
        return False


def http_get(url: str, headers: dict | None = None, timeout: float = 5.0):
    """Body of a GET as text, or None if the address does not answer with 2xx."""
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with OPENER.open(req, timeout=timeout) as resp:
            if not 200 <= resp.status < 300:
                return None
            return resp.read(1_000_000).decode("utf-8", "replace")
    except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError):
        return None


def output_room(model, messages: list) -> int:
    """How many tokens the answer may use: everything left in the context after the prompt,
    unless the model has a fixed max_output_tokens that is smaller."""
    chars = sum(len(m.get("content") or "") for m in messages)
    prompt_tokens = int(chars / (model.chars_per_token or 3.0) * 1.05) + 64
    room = model.context - prompt_tokens - 256 if model.context else 4096
    if isinstance(model.max_output_tokens, int):
        room = min(room, model.max_output_tokens)
    return max(256, room)


def _request(model, messages: list, temperature: float, max_tokens: int | None, stream: bool) -> tuple:
    limit = max_tokens or output_room(model, messages)
    name = model.api_model or model.id
    if model.engine.api == "anthropic":
        system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
        body = {
            "model": name,
            "max_tokens": limit,
            "temperature": temperature,
            "stream": stream,
            "messages": [m for m in messages if m["role"] != "system"],
        }
        if system:
            body["system"] = system
        url = model.url + "/messages"
    else:
        body = {
            "model": name,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": limit,
            "stream": stream,
        }
        url = model.url + "/chat/completions"
    body.update(model.request_extra)
    return url, body


def _normalise_finish(reason):
    return "length" if reason == "max_tokens" else reason


def _prompt_tokens(usage):
    if isinstance(usage, dict):
        value = usage.get("prompt_tokens", usage.get("input_tokens"))
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


def _read_whole(payload: dict) -> tuple:
    used = _prompt_tokens(payload.get("usage"))
    if "choices" in payload:
        choice = payload["choices"][0]
        return (choice.get("message") or {}).get("content") or "", choice.get("finish_reason"), used
    blocks = payload.get("content") or []
    text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
    return text, payload.get("stop_reason"), used


def _read_stream(resp, deadline: float) -> tuple:
    parts, finish, finished, used = [], None, False, None
    for raw in resp:
        if time.time() > deadline:
            raise CallError("request ran past request_timeout_s")
        line = raw.decode("utf-8", "replace").strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            finished = True
            break
        try:
            chunk = json.loads(payload)
        except ValueError:
            continue
        used = _prompt_tokens(chunk.get("usage")) or _prompt_tokens((chunk.get("message") or {}).get("usage")) or used
        for choice in chunk.get("choices") or []:  # OpenAI-style chunk
            delta = choice.get("delta") or {}
            if delta.get("content"):
                parts.append(delta["content"])
            if choice.get("finish_reason"):
                finish, finished = choice["finish_reason"], True
        kind = chunk.get("type")  # Anthropic-style event
        if kind == "content_block_delta":
            text = (chunk.get("delta") or {}).get("text")
            if text:
                parts.append(text)
        elif kind == "message_delta":
            reason = (chunk.get("delta") or {}).get("stop_reason")
            if reason:
                finish, finished = reason, True
        elif kind == "message_stop":
            finished = True
            break
    if not finished:
        raise CallError("stream ended before the engine finished the response")
    return "".join(parts), finish, used


def chat(
    model,
    messages: list,
    temperature: float = 0.2,
    max_tokens: int | None = None,
    stream: bool | None = None,
    timeout: float | None = None,
) -> Reply:
    """Send one chat request to the engine currently serving `model`."""
    streaming = bool(model.stream) if stream is None else stream
    url, body = _request(model, messages, temperature, max_tokens, streaming)
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={**auth_headers(model), "Content-Type": "application/json"},
    )
    started = time.time()
    deadline = started + model.request_timeout_s if model.request_timeout_s else float("inf")
    if timeout is None:
        # Streaming: the socket timeout is the longest silence allowed. Not streaming: nothing
        # arrives until the whole answer is ready, so only the overall limit can apply.
        timeout = model.stall_timeout_s if body.get("stream") else (model.request_timeout_s or None)
    try:
        with OPENER.open(req, timeout=timeout) as resp:
            ctype = resp.headers.get("Content-Type", "")
            if body.get("stream") and "event-stream" in ctype:
                text, finish, used = _read_stream(resp, deadline)
            else:
                text, finish, used = _read_whole(json.loads(resp.read()))
    except urllib.error.HTTPError as exc:
        detail = exc.read(2000).decode("utf-8", "replace")
        retryable = exc.code >= 500 or exc.code in (408, 429)
        raise CallError(f"HTTP {exc.code}: {detail}", retryable=retryable, status=exc.code) from exc
    except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
        raise CallError(f"{type(exc).__name__}: {exc}") from exc
    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        raise CallError(f"unreadable response: {exc}") from exc
    return Reply(text=text, finish_reason=_normalise_finish(finish), seconds=time.time() - started, prompt_tokens=used)
