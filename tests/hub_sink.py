#!/usr/bin/env python3
"""Mock channel webhook for end-to-end runs: records every POST to a JSON-lines file, answers like Feishu."""
import http.server
import json
import sys
import time

PORT, LOG = int(sys.argv[1]), sys.argv[2]


class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", "0") or 0))
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps({"t": time.time(), "path": self.path, "body": json.loads(body or b"{}")}, ensure_ascii=False) + "\n")
        out = b'{"code":0,"msg":"success"}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


http.server.ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
