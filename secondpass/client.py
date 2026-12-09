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

    def __init__(self, message: str, retryable: bool = True):
        super().__init__(message)
        self.retryable = retryable


@dataclass
class Reply:
    text: str
    finish_reason: str | None
    seconds: float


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


def _request(model, messages: list, temperature: float, max_tokens: int | None) -> tuple:
    limit = max_tokens or model.max_output_tokens
    name = model.api_model or model.id
    if model.engine.api == "anthropic":
        system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
        body = {
            "model": name,
            "max_tokens": limit,
            "temperature": temperature,
            "stream": bool(model.stream),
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
            "stream": bool(model.stream),
        }
        url = model.url + "/chat/completions"
    body.update(model.request_extra)
    return url, body


def _normalise_finish(reason):
    return "length" if reason == "max_tokens" else reason


def _read_whole(payload: dict) -> tuple:
    if "choices" in payload:
        choice = payload["choices"][0]
        return (choice.get("message") or {}).get("content") or "", choice.get("finish_reason")
    blocks = payload.get("content") or []
    text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
    return text, payload.get("stop_reason")


def _read_stream(resp, deadline: float) -> tuple:
    parts, finish, finished = [], None, False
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
    return "".join(parts), finish


def chat(model, messages: list, temperature: float = 0.2, max_tokens: int | None = None) -> Reply:
    """Send one chat request to the engine currently serving `model`."""
    url, body = _request(model, messages, temperature, max_tokens)
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={**auth_headers(model), "Content-Type": "application/json"},
    )
    started = time.time()
    deadline = started + model.request_timeout_s
    timeout = model.stall_timeout_s if body.get("stream") else model.request_timeout_s
    try:
        with OPENER.open(req, timeout=timeout) as resp:
            ctype = resp.headers.get("Content-Type", "")
            if body.get("stream") and "event-stream" in ctype:
                text, finish = _read_stream(resp, deadline)
            else:
                text, finish = _read_whole(json.loads(resp.read()))
    except urllib.error.HTTPError as exc:
        detail = exc.read(2000).decode("utf-8", "replace")
        retryable = exc.code >= 500 or exc.code in (408, 429)
        raise CallError(f"HTTP {exc.code}: {detail}", retryable=retryable) from exc
    except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
        raise CallError(f"{type(exc).__name__}: {exc}") from exc
    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        raise CallError(f"unreadable response: {exc}") from exc
    return Reply(text=text, finish_reason=_normalise_finish(finish), seconds=time.time() - started)
