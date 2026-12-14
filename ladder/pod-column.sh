#!/usr/bin/env bash
# Controller side (dedi-2): wait for pod-prep, open the tunnel, run one ladder
# column, salvage the server log, terminate the pod (cst-e8p3, generalized
# from cst-b1v6 run-base-resume.sh / run-pair.sh).
#
#   ./ladder/pod-column.sh <podId> <pod.addr> <grid-tag> <env.json> [hold-dir]
#
# grid-tag: e.g. qwen38-27b-q8-low. env.json: the pod's /workspace/ladder/
# env.json after any edits (pod description, reasoning_effort, extras).
# hold-dir: if set, the column log is written THERE instead of ladder/ —
# the scoreboard heartbeat publishes from this working tree, so anything
# not yet ready for scutbench.scutl.org must live outside ladder/.
set -uo pipefail
POD="${1:?podId}"; ADDR="${2:?pod.addr file}"; TAG="${3:?grid tag}"; ENVJ="${4:?env.json}"
HOLD="${5:-}"
REPO="$(cd "$(dirname "$0")/.." && pwd)"
read HOST PORT < "$ADDR"
SSHKEY="${RUNPOD_SSH_KEY:-$HOME/.ssh/runpod_ladder}"
SSHOPTS="-i $SSHKEY -o BatchMode=yes -o StrictHostKeyChecking=accept-new -p $PORT"
LPORT="${LPORT:-18082}"
K=$(tr -d '[:space:]' < "${RUNPOD_KEY_FILE:-$HOME/.config/rupod-key.txt}")
LOGDIR="${HOLD:-$REPO/ladder}"; mkdir -p "$LOGDIR"

while ! ssh $SSHOPTS root@$HOST 'grep -q PREP_DONE /root/pod-prep.log' 2>/dev/null; do
  ssh $SSHOPTS root@$HOST 'grep -q "^!!" /root/pod-prep.log' 2>/dev/null \
    && { echo "pod-prep failed"; ssh $SSHOPTS root@$HOST 'tail -n 20 /root/pod-prep.log'; break; }
  sleep 60
done
echo "=== $(date -u +%FT%TZ) pod-prep done"
# kill a stale tunnel by pid (never pkill -f: it matches this shell)
for p in $(pgrep -f "ssh.*-L $LPORT:127.0.0.1:8080"); do kill "$p" 2>/dev/null; done; sleep 1
if ssh $SSHOPTS -N -f -L $LPORT:127.0.0.1:8080 root@$HOST && curl -sf "http://127.0.0.1:$LPORT/v1/models" >/dev/null; then
  cd "$REPO"
  echo "=== $(date -u +%FT%TZ) column $TAG start (pod $POD)"
  GRID_TAG="$TAG" SUBJECT_URL="http://127.0.0.1:$LPORT" ENV_JSON="$ENVJ" \
    SUBJECT_EXTRA="${SUBJECT_EXTRA:-}" \
    ./ladder/grid-column.sh 2>&1 | tee -a "$LOGDIR/grid-$TAG-column.log"
  echo "=== $(date -u +%FT%TZ) column $TAG done"
else
  echo "!! tunnel or /v1/models failed; not running the column"
fi
scp -i "$SSHKEY" -o BatchMode=yes -P "$PORT" "root@$HOST:/workspace/ladder/llama-server.log" \
  "$LOGDIR/llama-server-$TAG.log" 2>/dev/null
curl -sS -X POST https://api.runpod.io/graphql -H "Authorization: Bearer $K" -H 'Content-Type: application/json' \
  -d "{\"query\":\"mutation { podTerminate(input:{podId:\\\"$POD\\\"}) }\"}"
echo; echo "=== $(date -u +%FT%TZ) pod $POD terminate requested; COLUMN_DONE"
