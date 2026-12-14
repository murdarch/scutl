#!/usr/bin/env bash
# Print "<ip> <port>" for a pod's public ssh (22/tcp) mapping, via GraphQL.
#   ./ladder/pod-addr.sh <podId>   > pod.addr
# Exits 1 while the runtime has no port mapping yet (pod still booting).
set -euo pipefail
K=$(tr -d '[:space:]' < "${RUNPOD_KEY_FILE:-$HOME/.config/rupod-key.txt}")
POD="${1:?podId}"
curl -fsS -X POST https://api.runpod.io/graphql \
  -H "Authorization: Bearer $K" -H 'Content-Type: application/json' \
  -d "{\"query\":\"{ pod(input:{podId:\\\"$POD\\\"}) { runtime { ports { ip publicPort privatePort type } } } }\"}" \
| python3 -c '
import sys, json
r = (json.load(sys.stdin).get("data") or {}).get("pod") or {}
for p in ((r.get("runtime") or {}).get("ports") or []):
    if p["privatePort"] == 22: print(p["ip"], p["publicPort"]); sys.exit(0)
sys.exit(1)'
