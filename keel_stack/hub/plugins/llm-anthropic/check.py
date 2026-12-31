#!/usr/bin/env python3
"""llm-anthropic probe: one tiny Messages API call. Prints the keel probe result (one JSON line)."""
import json
import os
import sys
import time
import urllib.error
import urllib.request


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def result(ok, message, latency_ms=None, metrics=None):
    out = {"ok": ok, "message": message[:300]}
    if latency_ms is not None:
        out["latency_ms"] = round(latency_ms, 1)
    if metrics:
        out["metrics"] = metrics
    print(json.dumps(out))
    return 0 if ok else 1


def main():
    p = lambda k, d="": os.environ.get("KEEL_PARAM_" + k, d).strip()  # noqa: E731
    model, key, base = p("MODEL"), p("API_KEY"), p("BASE_URL", "https://api.anthropic.com").rstrip("/")
    if not model or not key:
        return result(False, "model and api_key are required (api_key is empty in the prober environment)")
    timeout = max(1.0, float(os.environ.get("KEEL_PROBE_TIMEOUT_SECONDS", "30")) - 1)
    body = {"model": model, "max_tokens": int(p("MAX_TOKENS", "16") or 16),
            "messages": [{"role": "user", "content": p("PROMPT", "Reply with the single word OK.")}]}
    req = urllib.request.Request(f"{base}/v1/messages", data=json.dumps(body).encode(), method="POST",
                                 headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json",
                                          "user-agent": "keel-stack-probe/1"})
    start = time.monotonic()
    try:
        with urllib.request.build_opener(NoRedirect).open(req, timeout=timeout) as resp:
            status, raw = resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read().decode("utf-8", "replace")
    except Exception as exc:  # network error, timeout
        return result(False, f"{model}: request failed: {exc}", (time.monotonic() - start) * 1000)
    ms = (time.monotonic() - start) * 1000
    if status != 200:
        try:
            detail = json.loads(raw).get("error", {}).get("message", "")
        except (ValueError, AttributeError):
            detail = raw[:200]
        return result(False, f"{model}: HTTP {status} {detail}".strip(), ms)
    try:
        data = json.loads(raw)
        text = "".join(b.get("text", "") for b in data.get("content") or [] if isinstance(b, dict))
        usage = data.get("usage") or {}
    except (ValueError, AttributeError):
        return result(False, f"{model}: HTTP 200 but the body is not a Messages API response", ms)
    if not text.strip():
        return result(False, f"{model}: empty reply (stop_reason {data.get('stop_reason')})", ms)
    limit = float(os.environ.get("KEEL_PARAM_MAX_LATENCY_SECONDS", "0") or 0)
    metrics = {"output_tokens": usage.get("output_tokens", 0)}
    if limit and ms > limit * 1000:
        return result(False, f"{model}: answered in {ms / 1000:.1f}s (max {limit:g}s)", ms, metrics)
    return result(True, f"{model}: answered in {ms / 1000:.1f}s", ms, metrics)


if __name__ == "__main__":
    sys.exit(main())
