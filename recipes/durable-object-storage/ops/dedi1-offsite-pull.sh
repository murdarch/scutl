#!/usr/bin/env bash
# dedi1-offsite-pull.sh — silo leg of the off-site ledger backup (cst-6tv0.21.2.1).
#
# PULL, not push: dedi-1 holds no Vultr credential. This runs on dedi-2
# (silo's custody host), fetches one day's staging set from dedi-1 over the
# v01 hop through a restrict,rrsync-ro ssh entry, verifies Hermit's
# SHA-256 manifest locally, and only then puts each file into silo under
# set dedi1-offsite. A manifest mismatch stops everything before a byte
# reaches the bucket; silo re-hashes on read-back on its own.
#
#   dedi1-offsite-pull.sh [YYYYMMDD]     # default: today UTC
#
# Cron on dedi-2: 35 14 * * *  (dedi-1 stages 13:30Z, pushes to B2 14:00Z).
# Env: SILO (silo CLI), PULL_HOST (ssh host alias), PULL_ROOT (local staging),
# KEEP_DAYS (local retention of pulled copies, default 3).
set -euo pipefail
DAY="${1:-$(date -u +%Y%m%d)}"
SILO="${SILO:-$HOME/.scutl/silo-venv/bin/silo}"
PULL_HOST="${PULL_HOST:-offsite-pull-dedi01}"
PULL_ROOT="${PULL_ROOT:-$HOME/.scutl/offsite-pull}"
KEEP_DAYS="${KEEP_DAYS:-3}"
SET_NAME="dedi1-offsite"
LOG="$PULL_ROOT/pull.log"
DIR="$PULL_ROOT/$DAY"
mkdir -p "$PULL_ROOT"
log() { echo "$(date -u +%FT%TZ) $DAY $*" | tee -a "$LOG"; }

if [ -f "$DIR/.silo-done" ]; then log "already put, nothing to do"; exit 0; fi

# 1. fetch (rrsync root IS the staging dir on the far side)
mkdir -p "$DIR"
if ! rsync -a --timeout=600 "$PULL_HOST:$DAY/" "$DIR/"; then
  log "FAIL rsync from $PULL_HOST:$DAY/ (staging missing or hop down)"; exit 2
fi
[ -s "$DIR/MANIFEST.sha256" ] || { log "FAIL no MANIFEST.sha256 in staging"; exit 3; }

# 2. verify Hermit's manifest BEFORE anything touches the bucket
if ! (cd "$DIR" && sha256sum -c --quiet --strict MANIFEST.sha256); then
  log "FAIL manifest mismatch; nothing put"; exit 4
fi
log "manifest clean: $(wc -l < "$DIR/MANIFEST.sha256") files"

# 3. silo put, one file at a time, manifest last; any park/refusal stops the run
rc=0
for f in $(awk '{print $2}' "$DIR/MANIFEST.sha256") MANIFEST.sha256; do
  if out=$("$SILO" put --set "$SET_NAME" "$DIR/$f" 2>&1); then
    log "put $f $(echo "$out" | python3 -c 'import sys,json;d=json.load(sys.stdin);print(d.get("key",""),d.get("sha256","")[:12])' 2>/dev/null)"
  else
    log "FAIL put $f: $out"; rc=5; break
  fi
done
# same shape as Hermit's push line so the two bell lines compare by eye
SHA12=$(awk '$2=="ledger-dolt-backup.tar"{print substr($1,1,12)}' "$DIR/MANIFEST.sha256")
[ $rc -eq 0 ] && { touch "$DIR/.silo-done"; log "OK set=$SET_NAME day=$DAY ledger_sha12=$SHA12"; }

# 4. local retention of pulled copies (the bucket is the record, not this dir)
find "$PULL_ROOT" -mindepth 1 -maxdepth 1 -type d -name '2*' -mtime +"$KEEP_DAYS" -exec rm -rf {} + 2>/dev/null || true
exit $rc
