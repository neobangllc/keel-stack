#!/usr/bin/env bash
# End-to-end: the quickstart demo against components stood up by the test-only
# tests/e2e/docker-compose.yml and a locally built relay image (KEEL_STACK_RELAY_IMAGE).
# Needs Docker; run by CI (job hub-e2e). Follows the manual steps of generated/hub/RUNNING.md with
# curl (reload, test alerts per severity, digest flush): the CLI never connects to anything.
# P0 (pulled metric), P1 (Sentry event), P1 (GitHub CI failure) and its resolve, resolved, P2 digest and the verify drill must reach the sink.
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
cp "$ROOT/examples/notification-hub/demo/.env.example" "$WORK/.env.example"
sed -i "s#\.\./\.\./\.\./\.keel-stack#$ROOT/.keel-stack#" "$WORK/stack.yml"
TOKEN="$(python3 -c 'import secrets;print(secrets.token_hex(16))')"
GH_SECRET="$(python3 -c 'import secrets;print(secrets.token_hex(16))')"
cat > "$WORK/.env" <<ENV
ALERT_RELAY_WEBHOOK_TOKEN=$TOKEN
ALERT_WEBHOOK_P0_PROD=http://host.docker.internal:$PORT/p0
ALERT_WEBHOOK_P1_OPS=http://host.docker.internal:$PORT/p1
ALERT_WEBHOOK_P2_DIGEST=http://host.docker.internal:$PORT/p2
KEEL_STACK_RELAY_IMAGE=$IMAGE
GITHUB_WEBHOOK_SECRET=$GH_SECRET
ENV
python3 "$ROOT/tests/hub_sink.py" "$PORT" "$SINK_LOG" & SINK_PID=$!
cd "$WORK"
"$KS" build
docker compose --env-file .env config --quiet
docker compose --env-file .env up -d
for i in $(seq 1 60); do curl -fsS http://127.0.0.1:9095/healthz >/dev/null 2>&1 && curl -fsS http://127.0.0.1:9093/-/ready >/dev/null 2>&1 && curl -fsS http://127.0.0.1:9090/-/ready >/dev/null 2>&1 && break; sleep 2; done
A="Authorization: Bearer $TOKEN"
check_loaded() {   # the "Is everything connected?" checks of RUNNING.md, by hand with curl
  curl -fsS http://127.0.0.1:9090/api/v1/rules | python3 -c "import json,sys; g=[x['name'] for x in json.load(sys.stdin)['data']['groups']]; assert any(n.startswith('hub-') for n in g), g"
  curl -fsS http://127.0.0.1:9093/api/v2/status | python3 -c "import json,sys; c=json.load(sys.stdin)['config']['original']; assert 'relay-p0' in c and 'relay-watchdog' in c"
  want=$(sha256sum generated/hub/relay/config.json | cut -c1-64)
  curl -fsS http://127.0.0.1:9095/healthz | python3 -c "import json,sys; assert json.load(sys.stdin)['config_sha256'] == '$want'"
  echo "  [PASS] rules loaded, Alertmanager routes present, relay config current"
}
check_loaded
# change a threshold, rebuild, reload by hand (RUNNING.md "Apply a new build")
sed -i 's/project_ref: abcdefghijklmnopqrst/project_ref: abcdefghijklmnopqrst\n    pull: { disk: { P1: 0.81, P0: 0.95 } }/' stack.yml
"$KS" build
curl -fsS -XPOST http://127.0.0.1:9090/-/reload
curl -fsS -XPOST http://127.0.0.1:9093/-/reload
curl -fsS -XPOST -H "$A" http://127.0.0.1:9095/-/reload >/dev/null
sleep 3
check_loaded
grep -q '>= 0.81' generated/hub/prometheus/rules/hub.rules.yml
curl -fsS http://127.0.0.1:9090/api/v1/rules | grep -q '0.81' && echo "  [PASS] reloaded Prometheus runs the new threshold"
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
# GitHub workflow_run webhook, signed like GitHub does (X-Hub-Signature-256): failure on main -> P1, success -> resolved
gh_post() {  # gh_post <conclusion> <event> -> HTTP status
  local body sig
  body=$(printf '{"action":"completed","repository":{"full_name":"demo-org/demo-app","default_branch":"main"},"workflow_run":{"name":"CI","event":"%s","head_branch":"main","conclusion":"%s","run_number":7,"head_sha":"abc1234","html_url":"https://github.com/demo-org/demo-app/actions/runs/7","actor":{"login":"dev"}}}' "$2" "$1")
  sig=$(printf '%s' "$body" | GH_SECRET="$GH_SECRET" python3 -c 'import hashlib,hmac,os,sys; print(hmac.new(os.environ["GH_SECRET"].encode(), sys.stdin.buffer.read(), hashlib.sha256).hexdigest())')
  curl -sS -o /dev/null -w '%{http_code}' -H "X-GitHub-Event: workflow_run" -H "X-Hub-Signature-256: sha256=$sig" -H "Content-Type: application/json" \
    --data-binary "$body" "http://127.0.0.1:9095/ingest/github?token=$TOKEN"
}
code=$(curl -sS -o /dev/null -w '%{http_code}' -H "X-GitHub-Event: workflow_run" -H "X-Hub-Signature-256: sha256=00" -H "Content-Type: application/json" \
  -d '{"action":"completed"}' "http://127.0.0.1:9095/ingest/github?token=$TOKEN")
[ "$code" = 401 ] && echo "  [PASS] /ingest/github rejects a bad signature" || { echo "  [FAIL] bad GitHub signature -> $code"; exit 1; }
code=$(gh_post failure pull_request)
[ "$code" = 202 ] && echo "  [PASS] pull request CI failure ignored" || { echo "  [FAIL] pull request run -> $code"; exit 1; }
code=$(gh_post failure push)
[ "$code" = 200 ] || { echo "  [FAIL] signed workflow_run failure -> $code"; exit 1; }
wait_for /p1 "[P1] [demo-app] CIWorkflowFailed" 90
gh_post success push >/dev/null
wait_for /p1 "[RESOLVED] [demo-app] CIWorkflowFailed" 120
wait_for /p0 "[P0] [supabase-demo] SupabaseDiskUsageHigh" 150
curl -fsS -X PUT -H "$A" --data-binary @generated/hub/demo/supabase-demo.normal.prom http://127.0.0.1:9095/demo/metrics/supabase-demo
wait_for /p0 "[RESOLVED] [supabase-demo] SupabaseDiskUsageHigh" 150
curl -fsS -H "$A" -H "Sentry-Hook-Resource: issue" -H "Content-Type: application/json" \
  -d '{"action":"created","data":{"issue":{"id":"102","title":"Deprecated API","level":"warning","project":{"slug":"demo-backend"}}}}' http://127.0.0.1:9095/ingest/sentry
# P2 reaches the relay after the P2 route's group_wait (30s); wait until it is buffered, then flush.
for i in $(seq 1 30); do
  curl -fsS -H "$A" http://127.0.0.1:9095/digest | grep -q '"issue_id": "102"' && break; sleep 3
done
curl -fsS -XPOST -H "$A" http://127.0.0.1:9095/digest/flush >/dev/null
wait_for /p2 "[P2 汇总]" 30
# test alerts per severity, exactly as RUNNING.md prints them
for sev in P0 P1; do
  curl -fsS -XPOST http://127.0.0.1:9093/api/v2/alerts -H 'Content-Type: application/json' \
    -d "[{\"labels\":{\"alertname\":\"HubDrill\",\"severity\":\"$sev\",\"signal\":\"drill\",\"project\":\"drill\"},\"annotations\":{\"title\":\"drill $sev\"}}]"
done
wait_for /p0 "[P0] [drill] HubDrill" 60
wait_for /p1 "[P1] [drill] HubDrill" 60
echo "hub compose e2e: OK"
