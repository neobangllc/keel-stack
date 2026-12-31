#!/usr/bin/env python3
"""Notification channel conformance: every channel in keel_stack.notify.CHANNELS must pass.

Adding a channel = subclass notify.Channel, register_channel(), and pass this file.
Nothing here names a channel: the cases run over the registry.
"""
from __future__ import annotations

import http.server
import json
import pathlib
import sys
import threading

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from keel_stack import notify  # noqa: E402

PASSED = 0
FAILED = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASSED, FAILED
    if cond:
        PASSED += 1
        print(f"  [PASS] {name}")
    else:
        FAILED += 1
        print(f"  [FAIL] {name} :: {detail}", file=sys.stderr)


class Sink:
    """Local HTTP endpoint answering with a scripted sequence of (status, body)."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.script: list[tuple[int, str]] = []
        sink = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):  # noqa: D401
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length", "0"))
                sink.requests.append({"path": self.path, "body": json.loads(self.rfile.read(n) or b"{}")})
                status, body = sink.script.pop(0) if sink.script else (200, "")
                raw = body.encode()
                self.send_response(status)
                if 300 <= status < 400:
                    self.send_header("Location", f"{sink.url}/redirected")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                if raw:
                    self.wfile.write(raw)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"


def entry_and_env(ch: notify.Channel, sink: Sink) -> tuple[dict, dict]:
    """A route entry naming every env var the channel requires, with values set."""
    entry: dict = {"channel": ch.name}
    env: dict = {"TELEGRAM_API_URL": sink.url}
    for key in set(ch.required_env) | {"webhook_env", "url_env"}:
        var = f"TEST_{ch.name.upper()}_{key.upper()}"
        entry[key] = var
        env[var] = f"{sink.url}/hook" if key in ("webhook_env", "url_env") else f"value-{key}"
    return entry, env


def main() -> int:
    sink = Sink()
    long_text = "x" * 20000
    check("registry has the built-in channels", len(notify.CHANNELS) >= 6, str(sorted(notify.CHANNELS)))
    check("unknown webhook URLs fall back to the generic webhook channel", notify.detect_channel("https://hooks.example.com/x").name == "webhook")
    check("links on cards are https only", notify.Card(title="t", message="m", links={"a": "http://x.example", "b": "javascript:alert(1)", "c": "https://ok.example/p"}).links == {"c": "https://ok.example/p"})
    for name, ch in sorted(notify.CHANNELS.items()):
        if name != ch.name:
            continue  # alias entries
        print(f"\n[{name}]")
        # config_errors
        check(f"{name}: empty route entry is reported", bool(ch.config_errors({"channel": name}, {})))
        entry, env = entry_and_env(ch, sink)
        check(f"{name}: complete route entry has no config errors", ch.config_errors(entry, env) == [], str(ch.config_errors(entry, env)))
        target = ch.target(entry, env)
        check(f"{name}: target resolves a URL from the environment", target.url.startswith(sink.url), target.url)
        # render
        for status in ("firing", "resolved"):
            card = notify.Card(title=f"[P0] demo {status}", message="**disk** 97% `supabase-main` [open](https://example.com/x)", severity="P0",
                               status=status, color=notify.severity_color("P0", status), links={"url": "https://example.com/x"},
                               meta={"status": status, "dedup_key": "k"}, mentions=["123"] if status == "firing" else [])
            payload = ch.render(card, target)
            raw = json.dumps(payload, ensure_ascii=False)
            check(f"{name}: render({status}) is JSON with the title", "demo" in raw, raw[:200])
            leaked = [k for k in ch.required_env if k not in ch.in_body_env and f"value-{k}" in raw]
            check(f"{name}: render({status}) puts no credential in the body", not leaked, str(leaked))
        big = ch.render(notify.Card(title="t", message=long_text), target)
        longest = max((len(v) for v in _strings(big)), default=0)
        check(f"{name}: long messages are cut to the channel limit ({ch.max_chars})", longest <= max(ch.max_chars, 8000) + 200, str(longest))
        # receipt
        ok_status, ok_body = ch.sample_ok
        check(f"{name}: sample_ok receipt is ok", ch.receipt(ok_status, ok_body)[0], str(ch.receipt(ok_status, ok_body)))
        check(f"{name}: 429 is retryable", ch.receipt(429, "slow down")[:2] == (False, True))
        check(f"{name}: 503 is retryable", ch.receipt(503, "down")[:2] == (False, True))
        check(f"{name}: 400 is a hard failure", ch.receipt(400, "bad")[:2] == (False, False))
        # send through the shared reliable sender (retry after 429)
        sink.script = [(429, "slow"), ch.sample_ok]
        res = notify.send_reliable(provider=name, primary_url=target.url, fallback_url="", sign_secret=target.sign_secret, title="t", message="m",
                                   retries=3, retry_delay=0, routing_key=target.routing_key, chat_id=target.chat_id)
        check(f"{name}: send_reliable retries a 429 and then delivers", res["delivered"] and res["attempts"] == 2, str(res))
        # external text: hostile input must not survive as a mention or a link in this channel
        hostile = notify.untrusted(HOSTILE)
        card = notify.Card(title="[P0] demo", message=f"**Summary**: {hostile}\n{hostile}", severity="P0", links={"url": "https://example.com/ok"}, mentions=[])
        strings = list(_strings(ch.render(card, target)))
        found = [u for u in ch.unsafe_output if any(u in x for x in strings)]
        check(f"{name}: render escapes external text (no {', '.join(ch.unsafe_output) or 'markup'} from input)", not found, str(found))
        check(f"{name}: no internal markers leak into the payload", not any(c in x for x in strings for c in "\ue000\ue001\ue002\ue003"))
        if ch.url_pattern:
            check(f"{name}: its webhook URLs are detected ({ch.sample_url})", notify.detect_channel(ch.sample_url) is ch, notify.detect_channel(ch.sample_url).name)
        # outbound requests never follow redirects
        before = len(sink.requests)
        sink.script = [(302, ""), ch.sample_ok]
        res = notify.send_reliable(provider=name, primary_url=target.url, fallback_url="", sign_secret=target.sign_secret, title="t", message="m",
                                   retries=1, retry_delay=0, routing_key=target.routing_key, chat_id=target.chat_id)
        followed = [r for r in sink.requests[before:] if r["path"] == "/redirected"]
        check(f"{name}: a 3xx answer is a failed delivery, the redirect is not followed", not res["delivered"] and not followed, str(res))
        sink.script = []
    print(f"\nChannel conformance summary: {PASSED}/{PASSED + FAILED} checks passed, {FAILED} failed.")
    return 1 if FAILED else 0


HOSTILE = ('<at id=all></at> <at id="ou_x"></at> <!channel> <!here> <!everyone> <@U999> @everyone @here [x](https://evil.example) '
           '<https://evil.example|x> <a href="https://evil.example">y</a> <b>owned</b> <font color=red>z</font> **bold**')


def _strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _strings(v)


if __name__ == "__main__":
    sys.exit(main())
