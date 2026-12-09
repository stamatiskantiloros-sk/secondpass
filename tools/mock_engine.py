#!/usr/bin/env python3
"""A stand-in inference engine for trying secondpass without GPUs.

It speaks both API dialects (/v1/chat/completions and /v1/messages), streams, and answers
each secondpass phase with canned output for a tiny job: write fizzbuzz.py and a README.
The first draft of fizzbuzz.py has a real bug, so the second pass has something to catch.

Flags let you inject the failures the orchestrator must survive:
  --fail-file F        F holds a number N; the next N starts exit with an error
  --load-seconds S     take S seconds to come up
  --bad-canary         come up but answer the canary prompt wrongly
  --garbage N          the first N real answers are unusable text
  --die-file F --die-after N   crash once, on the Nth real request
  --ctx N              context window in tokens (a token is 4 characters here). Prompts that
                       do not fit, or leave no room for max_tokens, get HTTP 400
  --truncate           with --ctx: silently drop the start of prompts that do not fit
  --max-ctx N          the "hardware limit": refuse to start if --ctx is larger than this
  --report-ctx         tell clients the context size at /props, like llama.cpp does
  --no-usage           do not report token counts
  --ctx-chars N        behave like a server whose context window is too small: only the
                       last N characters of a prompt are seen
  --bad-json           cannot return the JSON object the verification asks for
  --lazy               as a reviewer: find nothing and fix nothing
  --bad-author         as an author: never fix the bug
"""
import argparse
import json
import os
import re
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BAD = '''def fizzbuzz(n):
    if n % 3 == 0:
        return "Fizz"
    if n % 5 == 0:
        return "Buzz"
    if n % 15 == 0:
        return "FizzBuzz"
    return str(n)
'''
GOOD = '''def fizzbuzz(n):
    if n % 15 == 0:
        return "FizzBuzz"
    if n % 3 == 0:
        return "Fizz"
    if n % 5 == 0:
        return "Buzz"
    return str(n)
'''
README = """# fizzbuzz

`fizzbuzz(n)` returns "Fizz" for multiples of 3, "Buzz" for multiples of 5,
"FizzBuzz" for multiples of both, and the number as a string otherwise.

    from fizzbuzz import fizzbuzz
    print(fizzbuzz(15))
"""
PLAN = {
    "summary": "Write the function and document it.",
    "tasks": [
        {
            "id": "t1",
            "title": "Implement fizzbuzz",
            "type": "code",
            "spec": "Create fizzbuzz.py with a function fizzbuzz(n) that returns 'Fizz' for multiples of 3, "
            "'Buzz' for multiples of 5, 'FizzBuzz' for multiples of both, else str(n).",
            "acceptance": ["fizzbuzz(3) == 'Fizz'", "fizzbuzz(5) == 'Buzz'", "fizzbuzz(15) == 'FizzBuzz'", "fizzbuzz(7) == '7'"],
            "depends_on": [],
            "inputs": [],
            "outputs": ["fizzbuzz.py"],
        },
        {
            "id": "t2",
            "title": "Write the README",
            "type": "writing",
            "spec": "Create README.md explaining what fizzbuzz(n) in fizzbuzz.py returns, with a usage example.",
            "acceptance": ["States the rule for 3, 5 and both", "Shows a usage example"],
            "depends_on": [],
            "inputs": [],
            "outputs": ["README.md"],
        },
    ],
}

OPTS = None
COUNT = {"real": 0}
ADMIN = {"loaded": None, "history": [], "max_tokens_seen": []}  # for engines that load/unload through an HTTP API


def block(path: str, content: str, notes: str = "mock") -> str:
    return f"<<<FILE {path}>>>\n{content}<<<END FILE>>>\n<<<NOTES>>>\n{notes}\n<<<END NOTES>>>\n"


def answer(prompt: str) -> str:
    match = re.search(r"# secondpass phase: (\w+)(?: task: (\S+) round: (\d+))?", prompt)
    if not match:
        return "nope" if OPTS.bad_canary else "ready"
    phase, task, rnd = match.group(1), match.group(2) or "", int(match.group(3) or 0)

    if phase == "verifyjson":
        token = re.search(r'"token": "(\w+)"', prompt)
        return "Sure! Here you go." if OPTS.bad_json or not token else json.dumps({"ok": True, "token": token.group(1)})
    if phase == "verifyfiles":
        wanted = re.search(r"file named (\S+) whose only content is the line: (\S+)", prompt)
        return block(wanted.group(1), wanted.group(2) + "\n") if wanted else "?"
    if phase == "verifytokens":
        return "ok"
    if phase == "verifycontext":
        phrase = re.search(r"The passphrase is (\S+)\. Remember it", prompt)
        return phrase.group(1) if phrase else "I do not know."

    COUNT["real"] += 1
    if OPTS.die_file and COUNT["real"] == OPTS.die_after and not Path(OPTS.die_file).exists():
        Path(OPTS.die_file).write_text("died once")
        os._exit(1)
    if COUNT["real"] <= OPTS.garbage:
        return "I am not sure what you would like me to do here."

    if phase == "scope":
        return "Here is the plan.\n```json\n" + json.dumps(PLAN, indent=1) + "\n```"
    if phase == "draft":
        section = re.search(r"## Files you must produce\n(.*?)\n\n", prompt, re.S)
        paths = re.findall(r"^- (\S+)$", section.group(1), re.M) if section else []
        paths = paths or [f"{task}.txt"]
        out = []
        for path in paths:
            if path.endswith("fizzbuzz.py"):
                fixed = rnd > 1 and not OPTS.bad_author
                out.append(block(path, GOOD if fixed else BAD, "first version"))
            elif path.endswith("README.md"):
                out.append(block(path, README))
            else:
                out.append(block(path, f"Result for {task}, written by {OPTS.name}.\n"))
        return "\n".join(out)
    if phase == "review":
        if BAD.strip() in prompt and not OPTS.lazy:
            finding = {
                "severity": "critical",
                "location": "fizzbuzz.py, order of the checks",
                "issue": "Multiples of 15 return 'Fizz' because the n % 3 test runs before the n % 15 test.",
                "suggestion": "Test n % 15 first.",
            }
            return json.dumps({"criteria": [], "findings": [finding], "summary": "One blocker: fizzbuzz(15) is wrong."})
        return json.dumps({"criteria": [], "findings": [], "summary": "No defects found."})
    if phase in ("revise", "fix"):
        if "fizzbuzz.py" in prompt:
            return block("fizzbuzz.py", BAD if OPTS.lazy else GOOD, "f1: moved the n % 15 test to the top")
        return block("fix-notes.txt", "nothing to change\n")
    return "ready"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, *args):
        pass

    def _json(self, obj, code=200):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path in ("/health", "/v1/models"):
            self._json({"data": [{"id": OPTS.name}]})
        elif self.path == "/admin/state":
            self._json(ADMIN)
        elif self.path == "/props" and OPTS.report_ctx:
            self._json({"default_generation_settings": {"n_ctx": OPTS.ctx}})
        elif self.path == "/admin/ps":
            self._json({"models": [{"name": ADMIN["loaded"]}] if ADMIN["loaded"] else []})
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        if self.path in ("/admin/load", "/admin/unload"):
            action = self.path.rsplit("/", 1)[1]
            ADMIN["history"].append([action, body.get("model")])
            ADMIN["loaded"] = body.get("model") if action == "load" else None
            return self._json({"done": True})
        anthropic = self.path.endswith("/messages")
        if not anthropic and not self.path.endswith("/chat/completions"):
            return self._json({"error": "not found"}, 404)
        prompt = "\n".join(m["content"] for m in body.get("messages", []) if m.get("role") == "user")
        tokens = (len(prompt) + 3) // 4
        ADMIN["max_tokens_seen"].append(body.get("max_tokens"))
        if OPTS.ctx:
            if tokens > OPTS.ctx and OPTS.truncate:
                prompt = prompt[-OPTS.ctx * 4 :]
            elif tokens > OPTS.ctx:
                return self._json({"error": f"prompt has {tokens} tokens, context length is {OPTS.ctx}"}, 400)
            elif tokens + int(body.get("max_tokens") or 0) > OPTS.ctx:
                return self._json({"error": "prompt plus max_tokens exceeds the context length"}, 400)
        if OPTS.ctx_chars:
            prompt = prompt[-OPTS.ctx_chars :]
        text = answer(prompt)
        usage = {} if OPTS.no_usage else {"prompt_tokens": tokens, "completion_tokens": (len(text) + 3) // 4}
        if not body.get("stream"):
            if anthropic:
                counts = {"input_tokens": usage["prompt_tokens"], "output_tokens": usage["completion_tokens"]} if usage else {}
                return self._json({"content": [{"type": "text", "text": text}], "stop_reason": "end_turn", "usage": counts})
            return self._json({"choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}], "usage": usage})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        pieces = [text[i : i + 40] for i in range(0, len(text), 40)]
        for piece in pieces:
            if anthropic:
                event = {"type": "content_block_delta", "delta": {"type": "text_delta", "text": piece}}
            else:
                event = {"choices": [{"delta": {"content": piece}}]}
            self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
        if anthropic:
            self.wfile.write(b'data: {"type": "message_delta", "delta": {"stop_reason": "end_turn"}}\n\n')
            self.wfile.write(b'data: {"type": "message_stop"}\n\n')
        else:
            self.wfile.write(b'data: {"choices": [{"delta": {}, "finish_reason": "stop"}]}\n\n')
            self.wfile.write(b"data: [DONE]\n\n")


def main():
    global OPTS
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--port", type=int, required=True)
    p.add_argument("--name", default="mock")
    p.add_argument("--fail-file")
    p.add_argument("--load-seconds", type=float, default=0.0)
    p.add_argument("--bad-canary", action="store_true")
    p.add_argument("--garbage", type=int, default=0)
    p.add_argument("--die-file")
    p.add_argument("--die-after", type=int, default=0)
    p.add_argument("--ctx", type=int, default=0)
    p.add_argument("--truncate", action="store_true")
    p.add_argument("--max-ctx", type=int, default=0)
    p.add_argument("--report-ctx", action="store_true")
    p.add_argument("--no-usage", action="store_true")
    p.add_argument("--ctx-chars", type=int, default=0)
    p.add_argument("--bad-json", action="store_true")
    p.add_argument("--lazy", action="store_true")
    p.add_argument("--bad-author", action="store_true")
    OPTS = p.parse_args()

    if OPTS.fail_file and Path(OPTS.fail_file).exists():
        left = int(Path(OPTS.fail_file).read_text().strip() or 0)
        if left > 0:
            Path(OPTS.fail_file).write_text(str(left - 1))
            print(f"mock engine {OPTS.name}: simulated load failure ({left - 1} more to come)", flush=True)
            sys.exit(1)
    if OPTS.max_ctx and OPTS.ctx > OPTS.max_ctx:
        print(f"mock engine {OPTS.name}: out of memory: cannot allocate a {OPTS.ctx}-token context", flush=True)
        sys.exit(1)
    time.sleep(OPTS.load_seconds)
    server = ThreadingHTTPServer(("127.0.0.1", OPTS.port), Handler)
    print(f"mock engine {OPTS.name} listening on 127.0.0.1:{OPTS.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
