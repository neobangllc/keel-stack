#!/bin/sh
# Example script probe (stack.yml probes.queue-depth). keel-prober runs it every `every` with a hard
# `timeout`. Contract: exit 0 = ok, anything else = failed; optionally print one JSON line last:
#   {"ok": true|false, "message": "shown on the card", "latency_ms": 12, "metrics": {"name": 1.5}}
# Only the variables named under env: in stack.yml are set (here QUEUE_API_URL, QUEUE_TOKEN).
set -eu
depth=$(curl -fsS --max-time 10 -H "Authorization: Bearer ${QUEUE_TOKEN}" "${QUEUE_API_URL}/depth" | jq -r '.depth')
if [ "$depth" -gt 1000 ]; then
  echo "{\"ok\": false, \"message\": \"queue depth $depth > 1000\", \"metrics\": {\"queue_depth\": $depth}}"
  exit 1
fi
echo "{\"ok\": true, \"message\": \"queue depth $depth\", \"metrics\": {\"queue_depth\": $depth}}"
