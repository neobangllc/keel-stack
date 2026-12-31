#!/usr/bin/env python3
"""keel-prober: runs the script and plugin probes of `keel-stack build` and exports the results.

Standard library only. Reads KEEL_PROBER_CONFIG (generated/hub/prober/config.json). Every probe
runs on its own schedule (`every_seconds`), with a hard timeout (the whole process group is
killed), at most `max_concurrency` at a time. Prometheus scrapes GET /metrics, which only
serves the last results: a scrape never starts a check.

Probe contract (scripts and plugins): exit code 0 = ok, anything else = failed. Optionally the
last line of stdout is one JSON object:
  {"ok": true|false, "message": "...", "latency_ms": 123, "metrics": {"name": 1.5}}
`ok: false` fails the probe even with exit code 0; `message` is shown on the alert card;
`metrics` are exported as keel_probe_metric{probe, name}.

Endpoints: GET /healthz (public); GET /metrics and POST /-/reload need
Authorization: Bearer $KEEL_PROBER_TOKEN. Without that token the prober refuses to start.
A probe only sees the environment variables its config names (plus PATH, HOME, LANG), never the
prober's own token.
"""
from __future__ import annotations

import hmac
import http.server
import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
from typing import Any

TOKEN_ENV = "KEEL_PROBER_TOKEN"
MESSAGE_MAX = 200
OUTPUT_MAX = 64 * 1024
BASE_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TZ", "SSL_CERT_FILE")


def load_config() -> dict[str, Any]:
    path = os.environ.get("KEEL_PROBER_CONFIG", "/etc/keel-prober/config.json")
    with open(path, "r", encoding="utf-8") as fh:
        cfg = json.load(fh)
    if not isinstance(cfg, dict) or not isinstance(cfg.get("probes"), list):
        raise ValueError(f"{path}: expected {{probes: [...]}}")
    return cfg


def parse_output(code: int, stdout: str, stderr: str) -> dict[str, Any]:
    """Probe result from exit code and output (the contract in the module docstring)."""
    doc: dict[str, Any] = {}
    for line in reversed([ln.strip() for ln in stdout.splitlines() if ln.strip()]):
        if line.startswith("{"):
            try:
                parsed = json.loads(line)
                doc = parsed if isinstance(parsed, dict) else {}
            except json.JSONDecodeError:
                pass
        break
    ok = code == 0 and doc.get("ok", True) is not False
    message = str(doc.get("message") or "")
    if not message and not ok:
        tail = [ln for ln in (stderr or stdout).splitlines() if ln.strip()]
        message = (tail[-1].strip() if tail else "") or f"exit code {code}"
    metrics = {}
    for k, v in (doc.get("metrics") or {}).items() if isinstance(doc.get("metrics"), dict) else []:
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            metrics[str(k)[:64]] = float(v)
    latency = doc.get("latency_ms")
    return {"ok": ok, "message": message[:MESSAGE_MAX], "metrics": metrics,
            "latency": float(latency) / 1000 if isinstance(latency, (int, float)) and not isinstance(latency, bool) else None}


def probe_env(spec: dict[str, Any], environ: dict[str, str]) -> dict[str, str]:
    env = {k: environ[k] for k in BASE_ENV if k in environ}
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    for name, src in (spec.get("env") or {}).items():
        if isinstance(src, dict) and "from_env" in src:
            env[str(name)] = environ.get(str(src["from_env"]), "")
        elif isinstance(src, dict) and "value" in src:
            env[str(name)] = str(src["value"])
    env["KEEL_PROBE_NAME"] = str(spec.get("name"))
    env["KEEL_PROBE_TIMEOUT_SECONDS"] = f"{float(spec.get('timeout_seconds') or 30):g}"
    return env


def run_probe(spec: dict[str, Any], environ: dict[str, str] | None = None) -> dict[str, Any]:
    """Run one probe now. Never raises: a crash, a missing file or a timeout is a failed result."""
    timeout = float(spec.get("timeout_seconds") or 30)
    cmd = [str(c) for c in spec.get("command") or []]
    start = time.monotonic()
    if not cmd:
        return {"ok": False, "message": "no command", "metrics": {}, "latency": None, "duration": 0.0, "code": -1, "timed_out": False}
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                                env=probe_env(spec, dict(os.environ) if environ is None else environ),
                                cwd=os.path.dirname(cmd[-1]) if os.path.isabs(cmd[-1]) and os.path.isdir(os.path.dirname(cmd[-1])) else None,
                                start_new_session=True)
    except OSError as exc:
        return {"ok": False, "message": f"cannot start {cmd[0]}: {exc.strerror or exc}"[:MESSAGE_MAX], "metrics": {}, "latency": None,
                "duration": time.monotonic() - start, "code": -1, "timed_out": False}
    timed_out = False
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        out, err = proc.communicate()
    duration = time.monotonic() - start
    stdout = out[-OUTPUT_MAX:].decode("utf-8", "replace")
    stderr = err[-OUTPUT_MAX:].decode("utf-8", "replace")
    if timed_out:
        res = {"ok": False, "message": f"timed out after {timeout:g}s", "metrics": {}, "latency": None}
    else:
        res = parse_output(proc.returncode, stdout, stderr)
    res.update(duration=duration, code=proc.returncode if not timed_out else -9, timed_out=timed_out)
    return res


class Results:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.last: dict[str, dict[str, Any]] = {}
        self.runs: dict[tuple[str, str], int] = {}

    def record(self, name: str, res: dict[str, Any]) -> None:
        with self.lock:
            self.last[name] = {**res, "at": time.time()}
            key = (name, "success" if res["ok"] else ("timeout" if res.get("timed_out") else "failure"))
            self.runs[key] = self.runs.get(key, 0) + 1

    def forget_except(self, names: set[str]) -> None:
        with self.lock:
            self.last = {k: v for k, v in self.last.items() if k in names}


RESULTS = Results()


def _label(v: str) -> str:
    return v.replace("\\", "\\\\").replace("\n", " ").replace('"', '\\"')


def render_metrics() -> str:
    lines = ["# HELP keel_probe_success 1 if the last run of the probe succeeded.", "# TYPE keel_probe_success gauge"]
    with RESULTS.lock:
        last = dict(RESULTS.last)
        runs = dict(RESULTS.runs)
    for name, r in sorted(last.items()):
        lines.append(f'keel_probe_success{{probe="{_label(name)}"}} {1 if r["ok"] else 0}')
    lines += ["# HELP keel_probe_duration_seconds Wall time of the last run.", "# TYPE keel_probe_duration_seconds gauge"]
    lines += [f'keel_probe_duration_seconds{{probe="{_label(n)}"}} {r["duration"]:.3f}' for n, r in sorted(last.items())]
    lines += ["# HELP keel_probe_latency_seconds Latency the probe reported (latency_ms), else its wall time.", "# TYPE keel_probe_latency_seconds gauge"]
    lines += [f'keel_probe_latency_seconds{{probe="{_label(n)}"}} {(r["latency"] if r["latency"] is not None else r["duration"]):.3f}' for n, r in sorted(last.items())]
    lines += ["# TYPE keel_probe_exit_code gauge"]
    lines += [f'keel_probe_exit_code{{probe="{_label(n)}"}} {r["code"]}' for n, r in sorted(last.items())]
    lines += ["# TYPE keel_probe_last_run_timestamp_seconds gauge"]
    lines += [f'keel_probe_last_run_timestamp_seconds{{probe="{_label(n)}"}} {r["at"]:.3f}' for n, r in sorted(last.items())]
    lines += ["# HELP keel_probe_info The last message of the probe (shown on alert cards).", "# TYPE keel_probe_info gauge"]
    lines += [f'keel_probe_info{{probe="{_label(n)}",message="{_label(r["message"])}"}} 1' for n, r in sorted(last.items())]
    lines += ["# HELP keel_probe_metric Metrics the probe printed in its JSON result.", "# TYPE keel_probe_metric gauge"]
    for n, r in sorted(last.items()):
        lines += [f'keel_probe_metric{{probe="{_label(n)}",name="{_label(k)}"}} {v:g}' for k, v in sorted(r["metrics"].items())]
    lines += ["# TYPE keel_probe_runs_total counter"]
    lines += [f'keel_probe_runs_total{{probe="{_label(n)}",result="{res}"}} {c}' for (n, res), c in sorted(runs.items())]
    lines += ["# TYPE keel_prober_up gauge", "keel_prober_up 1"]
    return "\n".join(lines) + "\n"


class Scheduler:
    """One thread per probe, restarted as a whole when the config changes."""

    def __init__(self) -> None:
        self.stop_event: threading.Event | None = None
        self.lock = threading.Lock()

    def apply(self, cfg: dict[str, Any]) -> list[str]:
        with self.lock:
            if self.stop_event:
                self.stop_event.set()
            self.stop_event = stop = threading.Event()
            sem = threading.BoundedSemaphore(max(1, int(cfg.get("max_concurrency") or 8)))
            names = []
            for i, spec in enumerate(p for p in cfg.get("probes") or [] if isinstance(p, dict)):
                names.append(str(spec.get("name")))
                threading.Thread(target=self._loop, args=(spec, stop, sem, i * 0.5), name=f"probe-{spec.get('name')}", daemon=True).start()
            RESULTS.forget_except(set(names))
            return names

    @staticmethod
    def _loop(spec: dict[str, Any], stop: threading.Event, sem: threading.BoundedSemaphore, offset: float) -> None:
        every = max(1.0, float(spec.get("every_seconds") or 60))
        if stop.wait(min(offset, every)):
            return
        while not stop.is_set():
            started = time.monotonic()
            with sem:
                if stop.is_set():
                    return
                res = run_probe(spec)
            if not stop.is_set():
                RESULTS.record(str(spec.get("name")), res)
                if not res["ok"]:
                    sys.stderr.write(f"[keel-prober] {spec.get('name')}: FAILED: {res['message']}\n")
            stop.wait(max(0.0, every - (time.monotonic() - started)))

    def stop(self) -> None:
        with self.lock:
            if self.stop_event:
                self.stop_event.set()


SCHEDULER = Scheduler()


def make_handler(token: str) -> type[http.server.BaseHTTPRequestHandler]:
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            pass

        def _send(self, code: int, body: str, ctype: str = "application/json") -> None:
            raw = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _authorized(self) -> bool:
            header = str(self.headers.get("Authorization", ""))
            if token and header.startswith("Bearer ") and hmac.compare_digest(header[7:].strip().encode(), token.encode()):
                return True
            self._send(401, json.dumps({"error": f"unauthorized: send Authorization: Bearer <{TOKEN_ENV}>"}))
            return False

        def do_GET(self) -> None:
            path = urllib.parse.urlsplit(self.path).path
            if path in ("/healthz", "/readyz"):
                self._send(200, json.dumps({"status": "ok", "service": "keel-prober", "probes": sorted(RESULTS.last)}))
            elif path == "/metrics":
                if self._authorized():
                    self._send(200, render_metrics(), "text/plain; version=0.0.4")
            else:
                self._send(404, json.dumps({"error": "not found"}))

        def do_POST(self) -> None:
            if urllib.parse.urlsplit(self.path).path != "/-/reload":
                self._send(404, json.dumps({"error": "not found"}))
                return
            if not self._authorized():
                return
            try:
                names = SCHEDULER.apply(load_config())
            except (OSError, ValueError) as exc:
                self._send(500, json.dumps({"ok": False, "error": f"config not reloaded: {exc}"}))
                return
            self._send(200, json.dumps({"ok": True, "probes": names}))

    return Handler


def main() -> int:
    token = os.environ.get(TOKEN_ENV, "").strip()
    if not token:
        sys.stderr.write(f"[keel-prober] refusing to start: {TOKEN_ENV} is not set (Prometheus scrapes /metrics with it)\n")
        return 2
    try:
        cfg = load_config()
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"[keel-prober] refusing to start: {exc}\n")
        return 2
    names = SCHEDULER.apply(cfg)
    host, port = os.environ.get("KEEL_PROBER_HOST", "0.0.0.0"), int(os.environ.get("KEEL_PROBER_PORT", "9116"))
    server = http.server.ThreadingHTTPServer((host, port), make_handler(token))

    def _shutdown(_s: int, _f: Any) -> None:
        SCHEDULER.stop()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)
    sys.stderr.write(f"[keel-prober] listening on {host}:{port}; probes: {', '.join(names) or 'none'}\n")
    try:
        server.serve_forever()
    finally:
        SCHEDULER.stop()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
