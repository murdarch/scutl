#!/usr/bin/env bash
# dedi1-offsite-restore-stage.sh — stage the newest dedi1-offsite ledger
# backup FROM SILO for the monthly off-site restore drill (cst-6tv0.21.2).
#
# Runs on dedi-2 on the 1st of the month (bell job). It does a silo get
# (read-back re-hash is silo's) of the newest ledger-dolt-backup.tar and its
# day's MANIFEST.sha256 into ~/.scutl/offsite-restore/<YYYYMMDD>/, then checks
# the tar against that manifest a second time. The drill host pulls the dir
# over a restrict,rrsync-ro ssh entry. This exercises the SILO copy, not
# dedi-1 staging: the bytes come back out of the bucket.
#
#   dedi1-offsite-restore-stage.sh [YYYYMMDD]   # default: newest day in silo
set -euo pipefail
SILO="${SILO:-$HOME/.scutl/silo-venv/bin/silo}"
MANIFEST_LOG="${MANIFEST_LOG:-$HOME/.scutl/silo/manifest.jsonl}"
ROOT="${RESTORE_ROOT:-$HOME/.scutl/offsite-restore}"
KEEP_DAYS="${KEEP_DAYS:-7}"
LOG="$ROOT/stage.log"
mkdir -p "$ROOT"
log() { echo "$(date -u +%FT%TZ) $*" | tee -a "$LOG"; }

# newest put of each wanted file in set dedi1-offsite, optionally for one day
read -r DAY TARKEY MANKEY <<<"$(python3 - "$MANIFEST_LOG" "${1:-}" <<'PY'
import json, sys
log, want = sys.argv[1], sys.argv[2]
tar = man = None
for line in open(log):
    e = json.loads(line)
    if e.get("event") != "put" or e.get("set") != "dedi1-offsite": continue
    day = e["key"].split("/")[1][:8]
    if want and day != want: continue
    if e["key"].endswith("/ledger-dolt-backup.tar"): tar = e["key"]
    if e["key"].endswith("/MANIFEST.sha256"): man = e["key"]
if not (tar and man): sys.exit("no complete dedi1-offsite set found")
print(tar.split("/")[1][:8], tar, man)
PY
)"
DIR="$ROOT/$DAY"; mkdir -p "$DIR"
log "stage day=$DAY tar=$TARKEY"
"$SILO" get --into "$DIR" "$TARKEY" | python3 -c 'import sys,json; d=json.load(sys.stdin); sys.exit(0 if d.get("verified") else 1)' \
  || { log "FAIL silo get/read-back of $TARKEY"; exit 2; }
"$SILO" get --into "$DIR" "$MANKEY" >/dev/null || { log "FAIL silo get of $MANKEY"; exit 2; }
(cd "$DIR" && sha256sum -c --quiet --ignore-missing MANIFEST.sha256) || { log "FAIL manifest check in $DIR"; exit 3; }
log "OK staged $DIR ($(stat -c %s "$DIR/ledger-dolt-backup.tar") bytes), manifest matched"
find "$ROOT" -mindepth 1 -maxdepth 1 -type d -name '2*' -mtime +"$KEEP_DAYS" -exec rm -rf {} + 2>/dev/null || true
