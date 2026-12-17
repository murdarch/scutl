"""Cold target: the Archive-tier second home (cst-px98.2, rev 2).

The contract change Archive forces, absorbed without lying in either
direction (design ratified in the 2026-09-16 draft on the bead):

  - Standard fetches synchronously, so rev-1's rehearsal vocabulary is
    binary: green or red. Archive restores are explicit + ASYNC, so a
    rehearsal that starts and cannot yet fetch is NEITHER. Calling it
    green is green-washing; calling it red trains alarm-deafness. It
    is a THIRD state: PENDING, with its age quoted everywhere.
  - Phase A (this invocation): try the fetch; where the archive says
    'still retrieving', issue/refresh the restore request and append a
    pending line — per-key, with the FIRST requested-at preserved so a
    stuck restore ages honestly across invocations.
  - Phase B (a later invocation of the same op): fetch, re-hash
    against the SAME manifest (one manifest, two homes), convert each
    pending to green/red.
  - A pending older than the ratified restore_timeout_hours is a
    breach in its own name — restore-overdue — distinct from red
    (bytes wrong) and from rehearsal-overdue (never started). That
    wall lives in config['cold'] and is owner-set (configure-cold).

The cold copy is a SECOND target with its own inventory (cold-put
manifest events), written under the same append-only/digest walls:
mirrored bytes are re-hashed on read-back while still hot, and nothing
here trusts a storage-class header over a digest.
"""

from __future__ import annotations

import hashlib
from datetime import datetime

from .store import MissingObject, RestorePending, StoreUnreachable

COLD_WALLS = ("restore_timeout_hours", "restore_days")


def cold_config(config: dict) -> dict | None:
    """The ratified cold block, or None when rev-2 is not enabled."""
    cold = config.get("cold")
    if not cold:
        return None
    missing = [w for w in COLD_WALLS if w not in cold]
    if missing:
        raise ValueError(
            f"cold target unratified: missing {', '.join(missing)} — "
            f"run 'silo admin configure-cold' (owner act)")
    return cold


def store_chunks(entry: dict) -> list[dict]:
    return entry.get("chunks") or [
        {"key": entry["key"], "sha256": entry["sha256"],
         "size": entry["size"]}]


def cold_inventory(manifest: list[dict]) -> dict[str, dict]:
    """Store-keys the manifest says reached the cold target."""
    out: dict[str, dict] = {}
    for e in manifest:
        if e.get("event") == "cold-put":
            for c in e.get("chunks_cold", ()):
                out[c["key"]] = dict(c, mirrored_ts=e.get("ts"))
        elif e.get("event") == "delete":
            # a consented delete removes the logical key everywhere
            for c in store_chunks(e) if "sha256" in e else ():
                out.pop(c["key"], None)
    return out


def pending_since(cold_records: list[dict]) -> dict[str, str]:
    """key -> ISO ts of the FIRST unresolved pending. Later records
    resolve a key (fetched green or red) or re-pend it; re-pending
    never resets the clock — a stuck restore must age, not reset."""
    since: dict[str, str] = {}
    for rec in cold_records:
        for key in rec.get("resolved", ()):
            since.pop(key, None)
        for p in rec.get("pending", ()):
            since.setdefault(p["key"], p.get("since", rec["ts"]))
    return since


def proven_at(cold_records: list[dict],
              mirrored: dict[str, dict]) -> dict[str, str]:
    """store-key -> ISO ts of its most recent green cold proof (bytes
    fetched from the cold home and matched against the manifest).
    The put-time mirror is the first proof: _mirror_cold reads the
    bytes back from the cold home and re-hashes them before it writes
    the cold-put event, so a fresh mirror is proven as of its own ts,
    and only AGES into due. Records since cst-y0a6 list the keys they
    proved; an older FULL green record proved every key mirrored
    before it ran, and is read that way so a windowed rehearsal never
    re-proves from zero what a full one already proved."""
    proven: dict[str, str] = {key: c["mirrored_ts"]
                              for key, c in mirrored.items()
                              if c.get("mirrored_ts")}
    for rec in cold_records:
        if rec.get("outcome") == "unreachable":
            continue
        if "proven" in rec:
            for key in rec["proven"]:
                if proven.get(key, "") <= rec["ts"]:
                    proven[key] = rec["ts"]
        elif rec.get("outcome") == "green":
            for key, c in mirrored.items():
                mts = c.get("mirrored_ts")
                if (mts is None or mts <= rec["ts"]) and \
                        proven.get(key, "") <= rec["ts"]:
                    proven[key] = rec["ts"]
    return proven


def proof_age_days(entry: dict, mirrored: dict[str, dict],
                   proven: dict[str, str], now: datetime) -> float | None:
    """Oldest proof across the object's mirrored chunks, in days;
    None when some mirrored chunk has never been proven. Chunks the
    manifest never shows reaching the cold home are drift, named by
    rehearse_cold itself, and do not count as unproven here."""
    worst: float | None = 0.0
    for c in store_chunks(entry):
        if c["key"] not in mirrored:
            continue
        ts = proven.get(c["key"])
        if ts is None:
            return None
        age = (now - datetime.fromisoformat(ts)).total_seconds() / 86400
        worst = max(worst or 0.0, age)
    return worst


def select_due(inventory: dict[str, dict], mirrored: dict[str, dict],
               proven: dict[str, str], prior_pending: dict[str, str],
               due_days: float, budget_bytes: int | None,
               now: datetime) -> tuple[dict[str, dict], dict]:
    """The window (cst-y0a6): which logical objects this invocation
    fetches. Due = a pending to resolve, a chunk never proven, or a
    proof older than due_days. Never-proven first, then oldest proof
    first, so a budget starves nothing forever: whatever is deferred
    tonight is the oldest, hence first, next time. The budget bounds
    bytes fetched per run; the first due object always fits, so a
    single oversize object cannot stall the queue."""
    due: list[tuple[float, str, dict, int]] = []
    unselected_proven = 0
    for lkey, entry in sorted(inventory.items()):
        chunks = store_chunks(entry)
        size = sum(int(c.get("size", 0)) for c in chunks)
        if any(c["key"] in prior_pending for c in chunks):
            due.append((float("inf"), lkey, entry, size))
            continue
        age = proof_age_days(entry, mirrored, proven, now)
        if age is None:
            due.append((float("inf"), lkey, entry, size))
        elif age > due_days:
            due.append((age, lkey, entry, size))
        else:
            unselected_proven += 1
    due.sort(key=lambda t: (-t[0], t[1]))
    selected: dict[str, dict] = {}
    spent = 0
    deferred = 0
    for age, lkey, entry, size in due:
        if (budget_bytes is not None and selected
                and spent + size > budget_bytes):
            deferred += 1
            continue
        selected[lkey] = entry
        spent += size
    scope = {"due_days": due_days, "budget_bytes": budget_bytes,
             "due": len(due), "selected": len(selected),
             "selected_bytes": spent, "deferred": deferred,
             "unselected_proven": unselected_proven}
    return selected, scope


def stale_proofs(inventory: dict[str, dict], mirrored: dict[str, dict],
                 proven: dict[str, str], horizon_days: float,
                 now: datetime) -> dict:
    """Per-object proof health for the report: how many mirrored
    objects have no green proof inside the ratified horizon, and the
    oldest proof on the board. A windowed rehearsal that keeps running
    green while objects quietly age past the horizon would otherwise
    read as green; this is the line that says it is not."""
    never: list[str] = []
    stale: list[tuple[str, float]] = []
    oldest: float = 0.0
    for lkey, entry in sorted(inventory.items()):
        if not any(c["key"] in mirrored for c in store_chunks(entry)):
            continue                       # never-mirrored drift, named elsewhere
        age = proof_age_days(entry, mirrored, proven, now)
        if age is None:
            never.append(lkey)
        else:
            oldest = max(oldest, age)
            if age > horizon_days:
                stale.append((lkey, round(age, 1)))
    return {"horizon_days": horizon_days, "never_proven": never,
            "stale": stale, "oldest_proof_days": round(oldest, 1)}


def rehearse_cold(store, manifest: list[dict], inventory: dict[str, dict],
                  cold_records: list[dict], cold: dict,
                  now: datetime, due_days: float | None = None,
                  budget_bytes: int | None = None) -> dict:
    """One invocation of the two-phase spine. Pure over its inputs
    except the store calls; the caller appends the returned record.

    due_days=None fetches every mirrored chunk (rev 2 behaviour).
    With due_days set (cst-y0a6) only objects whose proof is older
    than that, never proven, or pending are fetched, oldest first,
    within budget_bytes; the never-mirrored check still covers the
    whole inventory because it costs no egress."""
    prior_pending = pending_since(cold_records)
    mirrored = cold_inventory(manifest)
    mismatches: list[dict] = []
    pending: list[dict] = []
    resolved: list[str] = []
    never_mirrored: list[str] = []
    proven: list[str] = []
    fetched = 0

    for lkey, entry in sorted(inventory.items()):
        for c in store_chunks(entry):
            if c["key"] not in mirrored:
                # absence is drift, not a fetch problem: the put
                # never reached the cold home (or its event did
                # not survive) — named separately from red
                never_mirrored.append(c["key"])

    scope = None
    if due_days is None:
        selected = inventory
    else:
        selected, scope = select_due(
            inventory, mirrored, proven_at(cold_records, mirrored),
            prior_pending, due_days, budget_bytes, now)

    try:
        for lkey, entry in sorted(selected.items()):
            for c in store_chunks(entry):
                key = c["key"]
                if key not in mirrored:
                    continue
                try:
                    part = store.get(key)
                except RestorePending:
                    first = prior_pending.get(key)
                    if first is None:
                        req = store.request_restore(
                            key, int(cold["restore_days"]))
                        pending.append({"key": key,
                                        "since": now.isoformat(),
                                        "request_http": req.get("http")})
                    else:
                        pending.append({"key": key, "since": first,
                                        "request_http": None})
                    continue
                except MissingObject:
                    mismatches.append({"key": key, "problem": "missing"})
                    if key in prior_pending:
                        resolved.append(key)
                    continue
                fetched += 1
                got = hashlib.sha256(part).hexdigest()
                if got != c["sha256"]:
                    mismatches.append({
                        "key": key, "problem": "digest",
                        "expected": c["sha256"], "actual": got})
                else:
                    proven.append(key)
                if key in prior_pending:
                    resolved.append(key)
    except StoreUnreachable as e:
        return {"ts": now.isoformat(), "target": "cold",
                "outcome": "unreachable", "why": str(e)[:200],
                "objects": len(inventory)}

    outcome = ("red" if mismatches or never_mirrored
               else "pending" if pending else "green")
    record = {"ts": now.isoformat(), "target": "cold",
              "outcome": outcome, "objects": len(inventory),
              "checked": len(selected),
              "fetched": fetched, "mismatches": mismatches,
              "pending": pending, "resolved": resolved,
              "never_mirrored": never_mirrored, "proven": proven}
    if scope is not None:
        record["scope"] = scope
    return record


def pending_breaches(cold_records: list[dict], cold: dict,
                     now: datetime) -> list[str]:
    """restore-overdue, by name: pendings older than the ratified
    restore_timeout_hours. Quoted in hours so a stuck restore
    surfaces in days, not at the next disaster."""
    out: list[str] = []
    timeout_h = float(cold["restore_timeout_hours"])
    for key, since in sorted(pending_since(cold_records).items()):
        age_h = (now - datetime.fromisoformat(since)
                 ).total_seconds() / 3600
        if age_h > timeout_h:
            out.append(
                f"restore-overdue: '{key}' has been pending "
                f"{age_h:.1f}h, restore_timeout_hours={timeout_h:g} — "
                f"the archive accepted a restore it has not delivered; "
                f"this is a provider fault to escalate, not a red "
                f"(bytes unproven, not disproven) and not a wait")
    return out
