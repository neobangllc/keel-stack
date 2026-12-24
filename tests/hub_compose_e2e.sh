#!/usr/bin/env bash
# End-to-end: the quickstart demo against components stood up by the test-only
# tests/e2e/docker-compose.yml and a locally built relay image (KEEL_STACK_RELAY_IMAGE).
# Needs Docker; run by CI (job hub-e2e). Also exercises `build --reload` and doctor's consistency checks.
# P0 (pulled metric), P1 (Sentry event), resolved, P2 digest and the verify drill must reach the sink.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
IMAGE="${KEEL_STACK_RELAY_IMAGE:-keel-stack-relay:e2e}"
WORK="$(mktemp -d)"; SINK_LOG="$WORK/sink.jsonl"; PORT=18080
KS="$ROOT/bin/keel-stack"
cleanup() { (cd "$WORK" && docker compose --env-file .env down -v >/dev/null 2>&1) || true; kill "${SINK_PID:-0}" 2>/dev/null || true; }
trap cleanup EXIT

if ! docker image inspect "$IMAGE" >/dev/null 2>&1; then
  docker build -q -f "$ROOT/services/alert-relay/Dockerfile" -t "$IMAGE" "$ROOT"
fi
cp "$ROOT/examples/notification-hub/demo/stack.yml" "$WORK/stack.yml"
cp "$ROOT/tests/e2e/docker-compose.yml" "$WORK/docker-compose.yml"
sed -i "s#\.\./\.\./\.\./\.keel-stack#$ROOT/.keel-stack#" "$WORK/stack.yml"
TOKEN="$(python3 -c 'import secrets;print(secrets.token_hex(16))')"
cat > "$WORK/.env" <<ENV
ALERT_RELAY_WEBHOOK_TOKEN=$TOKEN
ALERT_WEBHOOK_P0_PROD=http://host.docker.internal:$PORT/p0
ALERT_WEBHOOK_P1_OPS=http://host.docker.internal:$PORT/p1
ALERT_WEBHOOK_P2_DIGEST=http://host.docker.internal:$PORT/p2
KEEL_STACK_RELAY_IMAGE=$IMAGE
ENV
python3 "$ROOT/tests/hub_sink.py" "$PORT" "$SINK_LOG" & SINK_PID=$!
cd "$WORK"
"$KS" build
docker compose --env-file .env config --quiet
docker compose --env-file .env up -d
for i in $(seq 1 60); do curl -fsS http://127.0.0.1:9095/healthz >/dev/null 2>&1 && curl -fsS http://127.0.0.1:9093/-/ready >/dev/null 2>&1 && curl -fsS http://127.0.0.1:9090/-/ready >/dev/null 2>&1 && break; sleep 2; done
"$KS" doctor --fail-on missing      # reachable, rules loaded, routes and relay config current
# build --reload: change a threshold, rebuild with reload, doctor must still see everything current
sed -i 's/project_ref: abcdefghijklmnopqrst/project_ref: abcdefghijklmnopqrst\n    pull: { disk: { P1: 0.81, P0: 0.95 } }/' stack.yml
"$KS" build --reload
sleep 3
"$KS" doctor --fail-on missing
A="Authorization: Bearer $TOKEN"
curl -fsS -X PUT -H "$A" --data-binary @generated/hub/demo/supabase-demo.P0.prom http://127.0.0.1:9095/demo/metrics/supabase-demo
curl -fsS -H "$A" -H "Sentry-Hook-Resource: issue" -H "Content-Type: application/json" \
  -d '{"action":"created","data":{"issue":{"id":"101","title":"ZeroDivisionError","level":"error","project":{"slug":"demo-backend"}}}}' http://127.0.0.1:9095/ingest/sentry

wait_for() {  # wait_for <path> <title-substring> <timeout-seconds>
  local deadline=$(( $(date +%s) + $3 ))
  while [ "$(date +%s)" -lt "$deadline" ]; do
    if [ -f "$SINK_LOG" ] && python3 - "$SINK_LOG" "$1" "$2" <<'PY'
import json, sys
log, path, needle = sys.argv[1:4]
for line in open(log, encoding="utf-8"):
    d = json.loads(line)
    title = (((d["body"].get("card") or {}).get("header") or {}).get("title") or {}).get("content", "")
    if d["path"] == path and needle in title:
        sys.exit(0)
sys.exit(1)
PY
    then echo "  [PASS] $1: $2"; return 0; fi
    sleep 3
  done
  echo "  [FAIL] no card '$2' on $1 within $3s"; docker compose --env-file .env logs alert-relay | tail -n 40; return 1
}
wait_for /p1 "[P1] [demo-app] SentryIssue" 90
wait_for /p0 "[P0] [supabase-demo] SupabaseDiskUsageHigh" 150
curl -fsS -X PUT -H "$A" --data-binary @generated/hub/demo/supabase-demo.normal.prom http://127.0.0.1:9095/demo/metrics/supabase-demo
wait_for /p0 "[RESOLVED] [supabase-demo] SupabaseDiskUsageHigh" 150
curl -fsS -H "$A" -H "Sentry-Hook-Resource: issue" -H "Content-Type: application/json" \
  -d '{"action":"created","data":{"issue":{"id":"102","title":"Deprecated API","level":"warning","project":{"slug":"demo-backend"}}}}' http://127.0.0.1:9095/ingest/sentry
# P2 reaches the relay after the P2 route's group_wait (30s); wait until it is buffered, then flush.
for i in $(seq 1 30); do
  curl -fsS -H "$A" http://127.0.0.1:9095/digest | grep -q '"issue_id": "102"' && break; sleep 3
done
"$KS" digest flush >/dev/null
wait_for /p2 "[P2 汇总]" 30
"$KS" verify --yes --flush-digest
echo "hub compose e2e: OK"
