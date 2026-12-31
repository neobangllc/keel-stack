#!/usr/bin/env bash
# End-to-end: the quickstart demo against components stood up by the test-only
# tests/e2e/docker-compose.yml and a locally built relay image (KEEL_STACK_RELAY_IMAGE).
# Needs Docker; run by CI (job hub-e2e). Follows the manual steps of generated/hub/RUNNING.md with
# curl (reload, test alerts per severity, digest flush): the CLI never connects to anything.
# P0 (pulled metric), P1 (Sentry event), P1 (GitHub CI failure) and its resolve, resolved, P2 digest and the verify drill must reach the sink.
# Configurable probes (v0.11.0): an http assertion failure, a tcp failure, a script that fails and recovers,
# and the llm-anthropic plugin against a mock that starts failing (keel-prober image: KEEL_STACK_PROBER_IMAGE).
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
IMAGE="${KEEL_STACK_RELAY_IMAGE:-keel-stack-relay:e2e}"
PROBER_IMAGE="${KEEL_STACK_PROBER_IMAGE:-keel-stack-prober:e2e}"
WORK="$(mktemp -d)"; SINK_LOG="$WORK/sink.jsonl"; PORT=18080; TARGET_PORT=18081
chmod 755 "$WORK"                                  # keel-prober (non-root) reads the mounted stack directory
KS="$ROOT/bin/keel-stack"
cleanup() { (cd "$WORK" && docker compose --env-file .env --profile probes down -v >/dev/null 2>&1) || true; kill "${SINK_PID:-0}" "${TARGET_PID:-0}" 2>/dev/null || true; }
trap cleanup EXIT

if ! docker image inspect "$IMAGE" >/dev/null 2>&1; then
  docker build -q -f "$ROOT/services/alert-relay/Dockerfile" -t "$IMAGE" "$ROOT"
fi
if ! docker image inspect "$PROBER_IMAGE" >/dev/null 2>&1; then
  docker build -q -f "$ROOT/services/prober/Dockerfile" -t "$PROBER_IMAGE" "$ROOT"
fi
cp "$ROOT/examples/notification-hub/demo/stack.yml" "$WORK/stack.yml"
cp "$ROOT/tests/e2e/docker-compose.yml" "$WORK/docker-compose.yml"
cp "$ROOT/examples/notification-hub/demo/.env.example" "$WORK/.env.example"
sed -i "s#\.\./\.\./\.\./\.keel-stack#$ROOT/.keel-stack#" "$WORK/stack.yml"
rand() { python3 -c 'import secrets;print(secrets.token_hex(16))'; }
TOKEN="$(rand)"; ADMIN="$(rand)"; GH_SECRET="$(rand)"; SENTRY_SECRET="$(rand)"
# The sink answers like Feishu, but its URL is not a Feishu URL: name the channel for the test webhooks.
sed -i 's#P0: \[{ url: "${ALERT_WEBHOOK_P0}", at: \[all\] }\]#P0: [{ url: "${ALERT_WEBHOOK_P0}", channel: feishu, at: [all] }]#; s#P1: \["${ALERT_WEBHOOK_P1}"\]#P1: [{ url: "${ALERT_WEBHOOK_P1}", channel: feishu }]#; s#P2: \["${ALERT_WEBHOOK_P2}"\]#P2: [{ url: "${ALERT_WEBHOOK_P2}", channel: feishu }]#' "$WORK/stack.yml"
grep -q 'channel: feishu, at: \[all\]' "$WORK/stack.yml"
# probes against targets on the Docker host (tests/probe_target.py) and a script that reads a state file
cat >> "$WORK/stack.yml" <<YML
probes:
  e2e-http-assert:
    type: http
    url: http://host.docker.internal:$TARGET_PORT/broken
    expect: { status: [200], body_contains: '"ok":true' }
    every: 15s
    level: P1
  e2e-tcp:
    type: tcp
    target: host.docker.internal:1
    every: 15s
    level: P0
  e2e-script:
    type: script
    run: ./checks/flaky.sh
    every: 15s
    timeout: 5s
    level: P1
  e2e-llm:
    use: llm-anthropic
    with: { model: claude-haiku-5-5, api_key: "\${E2E_LLM_KEY}", base_url: "http://host.docker.internal:$TARGET_PORT" }
    every: 15s
    timeout: 10s
    level: P1
YML
mkdir -p "$WORK/checks" "$WORK/e2e-state"
cat > "$WORK/checks/flaky.sh" <<'SH'
#!/bin/sh
state=$(cat "$(dirname "$0")/../e2e-state/flaky" 2>/dev/null || echo fail)
if [ "$state" = ok ]; then echo '{"ok": true, "message": "flaky ok"}'; exit 0; fi
echo '{"ok": false, "message": "flaky check says fail (e2e)", "metrics": {"attempt": 1}}'
exit 1
SH
chmod 755 "$WORK/checks" "$WORK/e2e-state" "$WORK/checks/flaky.sh"
echo fail > "$WORK/e2e-state/flaky"; chmod 644 "$WORK/e2e-state/flaky"
printf 'KEEL_PROBER_TOKEN=\nE2E_LLM_KEY=\n' >> "$WORK/.env.example"
cat > "$WORK/.env" <<ENV
ALERT_RELAY_INGEST_TOKEN=$TOKEN
ALERT_RELAY_ADMIN_TOKEN=$ADMIN
ALERT_WEBHOOK_P0=http://host.docker.internal:$PORT/p0
ALERT_WEBHOOK_P1=http://host.docker.internal:$PORT/p1
ALERT_WEBHOOK_P2=http://host.docker.internal:$PORT/p2
KEEL_STACK_RELAY_IMAGE=$IMAGE
KEEL_STACK_PROBER_IMAGE=$PROBER_IMAGE
GITHUB_WEBHOOK_SECRET=$GH_SECRET
SENTRY_CLIENT_SECRET=$SENTRY_SECRET
KEEL_PROBER_TOKEN=$(rand)
E2E_LLM_KEY=e2e-llm-key
ENV
python3 "$ROOT/tests/hub_sink.py" "$PORT" "$SINK_LOG" & SINK_PID=$!
python3 "$ROOT/tests/probe_target.py" "$TARGET_PORT" & TARGET_PID=$!
cd "$WORK"
"$KS" build
docker compose --env-file .env --profile probes config --quiet
docker compose --env-file .env --profile probes up -d
for i in $(seq 1 60); do curl -fsS http://127.0.0.1:9095/healthz >/dev/null 2>&1 && curl -fsS http://127.0.0.1:9093/-/ready >/dev/null 2>&1 && curl -fsS http://127.0.0.1:9090/-/ready >/dev/null 2>&1 && break; sleep 2; done
A="Authorization: Bearer $TOKEN"
M="Authorization: Bearer $ADMIN"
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
curl -fsS -XPOST -H "$M" http://127.0.0.1:9095/-/reload >/dev/null
sleep 3
check_loaded
grep -q '>= 0.81' generated/hub/prometheus/rules/hub.rules.yml
curl -fsS http://127.0.0.1:9090/api/v1/rules | grep -q '0.81' && echo "  [PASS] reloaded Prometheus runs the new threshold"
# fail closed: no token anywhere -> 401; the admin token is not an ingest token
for path in /-/reload /digest/flush /webhook/alertmanager; do
  code=$(curl -s -o /dev/null -w '%{http_code}' -XPOST -d '{}' "http://127.0.0.1:9095$path")
  [ "$code" = 401 ] || { echo "  [FAIL] unauthenticated POST $path -> $code"; exit 1; }
done
code=$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:9095/metrics); [ "$code" = 401 ] || { echo "  [FAIL] /metrics without token -> $code"; exit 1; }
code=$(curl -s -o /dev/null -w '%{http_code}' -XPOST -H "$M" -d '{}' http://127.0.0.1:9095/webhook/alertmanager); [ "$code" = 401 ] || { echo "  [FAIL] admin token on ingest -> $code"; exit 1; }
echo "  [PASS] every protected endpoint rejects missing / wrong tokens"
# Prometheus scrapes the relay with the admin token file
for i in $(seq 1 30); do
  curl -fsS 'http://127.0.0.1:9090/api/v1/query?query=up%7Bjob%3D%22hub%2Falert-relay%22%7D' | grep -q '"1"\]' && break; sleep 2
done
curl -fsS 'http://127.0.0.1:9090/api/v1/query?query=up%7Bjob%3D%22hub%2Falert-relay%22%7D' | grep -q '"1"\]' && echo "  [PASS] Prometheus scrapes alert-relay /metrics with the admin token" \
  || { echo "  [FAIL] hub/alert-relay is not up in Prometheus"; exit 1; }
curl -fsS -X PUT -H "$M" --data-binary @generated/hub/demo/supabase-demo.P0.prom http://127.0.0.1:9095/demo/metrics/supabase-demo
sentry_post() {  # sentry_post <body> -> HTTP status; signed with the client secret like Sentry does (Sentry-Hook-Signature)
  local sig
  sig=$(printf '%s' "$1" | SECRET="$SENTRY_SECRET" python3 -c 'import hashlib,hmac,os,sys; print(hmac.new(os.environ["SECRET"].encode(), sys.stdin.buffer.read(), hashlib.sha256).hexdigest())')
  curl -sS -o /dev/null -w '%{http_code}' -H "Sentry-Hook-Resource: issue" -H "Sentry-Hook-Signature: $sig" -H "Content-Type: application/json" --data-binary "$1" http://127.0.0.1:9095/ingest/sentry
}
code=$(curl -s -o /dev/null -w '%{http_code}' -H "$A" -H "Sentry-Hook-Resource: issue" -H "Content-Type: application/json" -d '{"action":"created"}' http://127.0.0.1:9095/ingest/sentry)
[ "$code" = 401 ] && echo "  [PASS] unsigned Sentry event rejected even with the ingest token" || { echo "  [FAIL] unsigned Sentry -> $code"; exit 1; }
code=$(sentry_post '{"action":"created","data":{"issue":{"id":"101","title":"ZeroDivisionError <at id=all></at>","level":"error","project":{"slug":"demo-backend"}}}}')
[ "$code" = 200 ] || { echo "  [FAIL] signed Sentry event -> $code"; exit 1; }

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
python3 - "$SINK_LOG" <<'PY'
import json, sys
cards = [json.loads(l)["body"]["card"] for l in open(sys.argv[1], encoding="utf-8") if json.loads(l)["path"] == "/p1"]
text = json.dumps(cards, ensure_ascii=False)
assert "ZeroDivisionError" in text and "<at id=all>" not in text, text[:800]
PY
echo "  [PASS] injected <at id=all> in a Sentry title is escaped on the card"
# GitHub workflow_run webhook, signed like GitHub does (X-Hub-Signature-256): failure on main -> P1, success -> resolved
gh_post() {  # gh_post <conclusion> <event> [signature override] -> HTTP status
  local body sig
  body=$(printf '{"action":"completed","repository":{"full_name":"demo-org/demo-app","default_branch":"main"},"workflow_run":{"name":"CI","event":"%s","head_branch":"main","conclusion":"%s","run_number":7,"head_sha":"abc1234","html_url":"https://github.com/demo-org/demo-app/actions/runs/7","actor":{"login":"dev"}}}' "$2" "$1")
  sig=$(printf '%s' "$body" | GH_SECRET="$GH_SECRET" python3 -c 'import hashlib,hmac,os,sys; print(hmac.new(os.environ["GH_SECRET"].encode(), sys.stdin.buffer.read(), hashlib.sha256).hexdigest())')
  sig="${3:-$sig}"
  curl -sS -o /dev/null -w '%{http_code}' -H "X-GitHub-Event: workflow_run" -H "X-Hub-Signature-256: sha256=$sig" -H "Content-Type: application/json" \
    --data-binary "$body" "http://127.0.0.1:9095/ingest/github"
}
code=$(gh_post failure push 0000)
[ "$code" = 401 ] && echo "  [PASS] /ingest/github rejects a bad signature" || { echo "  [FAIL] bad GitHub signature -> $code"; exit 1; }
code=$(gh_post failure pull_request)
[ "$code" = 202 ] && echo "  [PASS] pull request CI failure ignored" || { echo "  [FAIL] pull request run -> $code"; exit 1; }
code=$(gh_post failure push)
[ "$code" = 200 ] || { echo "  [FAIL] signed workflow_run failure -> $code"; exit 1; }
wait_for /p1 "[P1] [demo-app] CIWorkflowFailed" 90
gh_post success push >/dev/null
wait_for /p1 "[RESOLVED] [demo-app] CIWorkflowFailed" 120
wait_for /p0 "[P0] [supabase-demo] SupabaseDiskUsageHigh" 150
curl -fsS -X PUT -H "$M" --data-binary @generated/hub/demo/supabase-demo.normal.prom http://127.0.0.1:9095/demo/metrics/supabase-demo
wait_for /p0 "[RESOLVED] [supabase-demo] SupabaseDiskUsageHigh" 150
code=$(sentry_post '{"action":"created","data":{"issue":{"id":"102","title":"Deprecated API","level":"warning","project":{"slug":"demo-backend"}}}}')
[ "$code" = 200 ] || { echo "  [FAIL] signed Sentry warning -> $code"; exit 1; }
# P2 reaches the relay after the P2 route's group_wait (30s); wait until it is buffered, then flush.
for i in $(seq 1 30); do
  curl -fsS -H "$M" http://127.0.0.1:9095/digest | grep -q '"issue_id": "102"' && break; sleep 3
done
curl -fsS -XPOST -H "$M" http://127.0.0.1:9095/digest/flush >/dev/null
wait_for /p2 "[P2 汇总]" 30
# test alerts per severity, exactly as RUNNING.md prints them
for sev in P0 P1; do
  curl -fsS -XPOST http://127.0.0.1:9093/api/v2/alerts -H 'Content-Type: application/json' \
    -d "[{\"labels\":{\"alertname\":\"HubDrill\",\"severity\":\"$sev\",\"signal\":\"drill\",\"project\":\"drill\"},\"annotations\":{\"title\":\"drill $sev\"}}]"
done
wait_for /p0 "[P0] [drill] HubDrill" 60
wait_for /p1 "[P1] [drill] HubDrill" 60
# heartbeat: Authorization header only
code=$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:9095/heartbeat/demo-nightly-job?token=$TOKEN"); [ "$code" = 401 ] || { echo "  [FAIL] heartbeat ?token= -> $code"; exit 1; }
curl -fsS -H "$A" http://127.0.0.1:9095/heartbeat/demo-nightly-job >/dev/null && echo "  [PASS] heartbeat with the Authorization header"
# dead-man's switch: pinged by the relay only when Alertmanager delivers the Watchdog
curl -fsS -H "$M" http://127.0.0.1:9095/metrics | grep -q '^keel_hub_watchdog_last_seen_timestamp_seconds' && echo "  [PASS] Watchdog reached the relay through Prometheus -> Alertmanager" \
  || { echo "  [FAIL] no Watchdog at the relay"; exit 1; }
# configurable probes
card_has() {  # card_has <path> <title-substring> <text> -> the newest such card contains <text>
  python3 - "$SINK_LOG" "$1" "$2" "$3" <<'PY'
import json, sys
log, path, title, needle = sys.argv[1:5]
cards = [json.loads(l)["body"]["card"] for l in open(log, encoding="utf-8") if json.loads(l)["path"] == path]
hit = [c for c in cards if title in c["header"]["title"]["content"]]
assert hit and needle in json.dumps(hit[-1], ensure_ascii=False), (title, needle, json.dumps(hit[-1:], ensure_ascii=False)[:600])
PY
}
wait_for /p1 "[P1] [e2e-http-assert] ProbeFailed" 150
card_has /p1 "[P1] [e2e-http-assert] ProbeFailed" "body assertion failed" || exit 1
echo "  [PASS] http probe card says the body assertion failed"
wait_for /p0 "[P0] [e2e-tcp] ProbeFailed" 150
wait_for /p1 "[P1] [e2e-script] ProbeFailed" 150
card_has /p1 "[P1] [e2e-script] ProbeFailed" "flaky check says fail" || exit 1     # "(e2e)" arrives escaped (&#40;e2e&#41;)
echo "  [PASS] script probe card shows the script's message"
echo ok > e2e-state/flaky
wait_for /p1 "[RESOLVED] [e2e-script] ProbeFailed" 180
if grep -q 'e2e-llm' "$SINK_LOG"; then echo "  [FAIL] llm probe alerted while the mock was healthy"; exit 1; fi
echo "  [PASS] llm-anthropic probe quiet while the endpoint answers"
curl -fsS -XPOST "http://127.0.0.1:$TARGET_PORT/control?llm=fail" >/dev/null
wait_for /p1 "[P1] [e2e-llm] ProbeFailed" 150
card_has /p1 "[P1] [e2e-llm] ProbeFailed" "HTTP 500" || exit 1
echo "  [PASS] llm probe card shows the API error"
curl -fsS 'http://127.0.0.1:9090/api/v1/query?query=up%7Bjob%3D%22hub%2Fprober%22%7D' | grep -q '"1"\]' && echo "  [PASS] Prometheus scrapes keel-prober with its token" \
  || { echo "  [FAIL] hub/prober is not up"; exit 1; }
echo "hub compose e2e: OK"
