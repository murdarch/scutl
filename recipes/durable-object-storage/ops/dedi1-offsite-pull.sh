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
# Cron on dedi-2: 35 8 * * * host-local CST = 14:35Z (dedi-1 stages 13:30Z,
# pushes to B2 14:00Z). After the puts: cold-backfill, rotate (cst-px98.2.1),
# and on Sundays a cold rehearsal; none of those change the exit code.
# Env: SILO (silo CLI), PULL_HOST (ssh host alias), PULL_ROOT (local staging),
# KEEP_DAYS (local retention of pulled copies, default 3), COLD_BUDGET_MB
# (cap on bytes the Sunday cold rehearsal fetches, default 2048).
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

# 0. drift preflight (cst-74xi): one MATCH/DRIFT/UNTRACKED/DIRTY line saying
#    whether the venv this job runs is what the repo holds at HEAD. Reports
#    only, never aborts. The tool lives in the town repo; absent, say so.
PREFLIGHT="${PREFLIGHT:-$HOME/seats/star/tools/drift-preflight/drift-preflight.sh}"
SILO_PKG="$(dirname "$(dirname "$SILO")")/lib/python3.11/site-packages/scutl_silo"
if [ -x "$PREFLIGHT" ]; then
  "$PREFLIGHT" --host dedi-2 --git-root "$(cd "$(dirname "$0")/../../.." && pwd)" --job silo-pull \
    --deployed "$SILO_PKG" --repo recipes/durable-object-storage/silo/scutl_silo | tee -a "$LOG"
else
  echo "$(date -u +%FT%TZ) drift ERROR job=silo-pull host=dedi-2 deployed=- repo=- (preflight tool missing)" | tee -a "$LOG"
fi

rc=0
if [ -f "$DIR/.silo-done" ]; then
  log "already put, nothing to pull (housekeeping still runs)"
else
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
  for f in $(awk '{print $2}' "$DIR/MANIFEST.sha256") MANIFEST.sha256; do
    if out=$("$SILO" put --set "$SET_NAME" "$DIR/$f" 2>&1); then
      log "put $f $(echo "$out" | python3 -c 'import sys,json;d=json.load(sys.stdin);print(d.get("key",""),d.get("sha256","")[:12], "cold=%s"%d.get("cold",{}).get("mirrored"))' 2>/dev/null)"
    else
      log "FAIL put $f: $out"; rc=5; break
    fi
  done
  # same shape as Hermit's push line so the two bell lines compare by eye
  SHA12=$(awk '$2=="ledger-dolt-backup.tar"{print substr($1,1,12)}' "$DIR/MANIFEST.sha256")
  [ $rc -eq 0 ] && { touch "$DIR/.silo-done"; log "OK set=$SET_NAME day=$DAY ledger_sha12=$SHA12"; }
fi

# 4. local retention of pulled copies (the bucket is the record, not this dir)
find "$PULL_ROOT" -mindepth 1 -maxdepth 1 -type d -name '2*' -mtime +"$KEEP_DAYS" -exec rm -rf {} + 2>/dev/null || true

# 5. heal the cold mirror: any object whose put-time mirror failed (or
#    predates rev 2) gets its cold copy now; a no-op on a clean night.
#    Never changes $rc — the pull line above is the bell's fact.
if out=$("$SILO" cold-backfill 2>&1); then
  log "cold-backfill $(echo "$out" | python3 -c 'import sys,json;d=json.load(sys.stdin);print("mirrored=%d failed=%d already=%d"%(len(d["mirrored"]),len(d["failed"]),d["already_mirrored"]))' 2>/dev/null)"
else
  log "WARN cold-backfill: $(echo "$out" | tail -1 | cut -c1-200)"
fi

# 6. rotation (cst-px98.2.1): hot -> cold-only for objects past the set's
#    ratified wall (silo admin configure-rotation, owner act). Without a
#    ratified wall this reports candidates=0 and does nothing.
if out=$("$SILO" rotate 2>&1); then
  log "rotate $(echo "$out" | python3 -c 'import sys,json;d=json.load(sys.stdin);print("rotated=%d held=%d candidates=%d"%(len(d["rotated"]),len(d["held"]),d["candidates"]))' 2>/dev/null)"
else
  log "WARN rotate: $(echo "$out" | tail -1 | cut -c1-200)"
fi

# 7. weekly cold rehearsal (Sundays UTC): the second home is proven by
#    its own re-hash, inside the report's 14-day cold horizon. The bell
#    is at its ratified job cap, so this rides here rather than as a job.
#    Windowed (cst-y0a6): each object is re-fetched once per ratified
#    rehearsal_interval_days, oldest proof first, at most COLD_BUDGET_MB
#    per run, so weekly egress is bounded by the window, not by the age
#    of the archive. `silo report` names any proof that ages past the
#    horizon, so deferral is visible, never silent.
if [ "$(date -u +%u)" = "7" ] || [ "${FORCE_COLD_REHEARSE:-0}" = "1" ]; then
  if out=$("$SILO" rehearse --cold --windowed --budget-mb "${COLD_BUDGET_MB:-2048}" 2>&1); then
    log "rehearse-cold $(echo "$out" | python3 -c 'import sys,json;d=json.load(sys.stdin);s=d.get("scope") or {};print("%s checked=%d/%d fetched=%d deferred=%d never_mirrored=%d mismatches=%d pending=%d"%(d["outcome"],d.get("checked",0),d.get("objects",0),d.get("fetched",0),s.get("deferred",0),len(d.get("never_mirrored",[])),len(d.get("mismatches",[])),len(d.get("pending",[]))))' 2>/dev/null)"
  else
    log "WARN rehearse-cold: $(echo "$out" | tail -1 | cut -c1-200)"
  fi
fi
exit $rc
