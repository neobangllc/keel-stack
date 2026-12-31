#!/usr/bin/env python3
"""Probe targets for the end-to-end run (tests/hub_compose_e2e.sh), on the Docker host.

  GET  /health        200 {"ok":true}
  GET  /broken        200 {"ok":false}            (an http probe asserting body_contains "ok":true fails)
  POST /v1/messages   Anthropic Messages API mock: OK reply, or HTTP 500 while /control?llm=fail
  POST /control?llm=ok|fail
"""
import http.server
import json
import sys
import urllib.parse

PORT = int(sys.argv[1])
STATE = {"llm": "ok"}


class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body):
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        if path == "/health":
            return self._send(200, {"ok": True})
        if path == "/broken":
            return self._send(200, {"ok": False})
        self._send(404, {})

    def do_POST(self):
        url = urllib.parse.urlsplit(self.path)
        self.rfile.read(int(self.headers.get("Content-Length", "0") or 0))
        if url.path == "/control":
            STATE.update({k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()})
            return self._send(200, STATE)
        if url.path == "/v1/messages":
            if self.headers.get("x-api-key") != "e2e-llm-key":
                return self._send(401, {"error": {"message": "invalid x-api-key"}})
            if STATE["llm"] == "fail":
                return self._send(500, {"error": {"message": "overloaded (e2e)"}})
            return self._send(200, {"content": [{"type": "text", "text": "OK"}], "usage": {"output_tokens": 1}})
        self._send(404, {})


http.server.ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
