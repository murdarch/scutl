#!/usr/bin/env bash
# Spend-cap guard for one RunPod pod (cst-e8p3, from cst-b1v6 cap-guard2.sh).
#   ./ladder/cap-guard.sh <podId> <threshold-file> [base-balance] [log]
#
# Rules learned the hard way (ledger memory runpod-cap-guard-and-a100-2026-12):
#   - the threshold is RE-READ FROM A FILE every loop, so raising the cap
#     mid-run reaches the running guard (a sed-edited literal never does;
#     a stale $40 guard killed a column at $39.77 after the cap went to $50)
#   - stop the guard by PID (echoed on start), never `pkill -f cap-guard`:
#     that pattern matches the caller's own shell and self-kills
#   - spend is measured as base balance minus current clientBalance; pass
#     the base explicitly or it is read once at start
#   - exits on its own when the account has zero pods
set -u
K=$(tr -d '[:space:]' < "${RUNPOD_KEY_FILE:-$HOME/.config/rupod-key.txt}")
POD="${1:?podId}"; CAPFILE="${2:?threshold file (USD)}"
LOG="${4:-${CAPFILE%/*}/cap-guard.log}"
query() { curl -sS -X POST https://api.runpod.io/graphql -H "Authorization: Bearer $K" \
  -H 'Content-Type: application/json' -d "$1"; }
balance() { query '{"query":"{ myself { clientBalance pods { id } } }"}' \
  | python3 -c 'import sys,json; d=json.load(sys.stdin)["data"]["myself"]; print(d["clientBalance"], len(d["pods"]))'; }
read BASE n0 <<<"$(balance)"
BASE="${3:-$BASE}"
echo "$(date -u +%FT%TZ) guard pid=$$ pod=$POD base=$BASE capfile=$CAPFILE" | tee -a "$LOG"
while true; do
  CAP=$(cat "$CAPFILE")
  read b n <<<"$(balance)"
  spend=$(python3 -c "print(round($BASE - $b, 3))")
  echo "$(date -u +%FT%TZ) balance=$b spend=$spend pods=$n cap=$CAP" >> "$LOG"
  [ "$n" = "0" ] && { echo "$(date -u +%FT%TZ) no pods; guard exits" >> "$LOG"; exit 0; }
  if python3 -c "import sys; sys.exit(0 if $spend >= $CAP else 1)"; then
    query "{\"query\":\"mutation { podTerminate(input:{podId:\\\"$POD\\\"}) }\"}" >> "$LOG"
    echo "$(date -u +%FT%TZ) CAP HIT: terminated $POD at spend=$spend" >> "$LOG"; exit 0
  fi
  sleep "${GUARD_INTERVAL:-300}"
done
