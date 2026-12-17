"""silo core: the guardrail component of recipe #9.

Manifest invariants enforced HERE, in code (recipe.yaml components.silo):
  - a put is not done until the read-back re-hash matches the digest
    computed BEFORE upload; only a match appends to the manifest, and
    provider metadata (ETag) is recorded as advisory, never trusted
  - writes are append-shaped: puts never address an existing key,
    deletion and teardown are approval-gated consented acts, and an
    over-cap put PARKS — silently deleting old backups to make room
    has no code path
  - key material never rides: the deny-list hard-refuses at put, and
    the refusal lands in the manifest log as evidence
  - the word 'restorable' has exactly one source: the rehearsal
    ledger; reports quote it, never memory, and an overdue or missing
    rehearsal is a named breach (deafness doctrine at the schedule)
  - escalation is STRUCTURAL: red/overdue rehearsal, inventory drift,
    cap breach, unreachable endpoint, and spend anomaly each append a
    named breach, and escalate=true derives from the breaches list
  - teardown is done when the rail says gone AND the store stops
    answering our keys; an undead subscription FAILS the teardown

Restored bytes are data at full width: nothing in this module parses,
executes, or routes on backup content — bytes go in hashed, come out
re-hashed, and get quoted, never obeyed.
"""

from __future__ import annotations

import fnmatch
import hashlib
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from . import approvals
from . import cold as coldmod
from .state import StateDir
from .store import (MissingObject, ObjectStore, Rail, RestorePending,
                    StoreUnreachable)

GB = 1_000_000_000          # decimal, matching provider pricing
MANIFEST_COPY_KEY = "_meta/manifest.jsonl"   # the one mutable key: the
# riding copy for disaster symmetry. It attests nothing about itself —
# the LOCAL manifest is authoritative (recipe.yaml invariant 2).

# Paths that never ride, regardless of config (the #3 boundary). The
# config's deny_globs ADD to these; nothing can subtract.
DENY_BUILTIN = ("*.key", "api.key", "s3.creds", "*.pem", "*.kek",
                "*secret*", "*custody*", "id_rsa*", "id_ed25519*")

WALLS = ("storage_cap_gb", "monthly_spend_cap_usd",
         "rehearsal_interval_days", "rehearsal_horizon_factor",
         "single_put_limit_mb")


class LimitRefused(Exception):
    """A code-enforced wall said no. Exit 5; never retried around."""


class DenyListed(LimitRefused):
    """Key material offered for backup. The #3 boundary, as an error."""


class IntegrityError(Exception):
    """Bytes or provider state failed verification. Loud by design."""


class UnknownKey(Exception):
    """No such logical key in the manifest inventory."""


class NotProvisioned(Exception):
    """No endpoint/creds yet; run 'silo admin provision' first."""


class WallsUnratified(Exception):
    """The five walls are not all set; run 'silo admin configure' first."""


class ColdRestorePending(Exception):
    """A cold-tier get found the archive still retrieving: a restore
    was requested, nothing was written, retry later. Neither an
    integrity failure nor a refusal (cst-px98.2 third state)."""


class Manager:
    def __init__(self, state: StateDir | None = None,
                 store: ObjectStore | None = None,
                 rail: Rail | None = None, now_fn=None,
                 cold_store=None):
        self.state = state or StateDir()
        self._injected_store = store
        self._injected_cold_store = cold_store
        self._rail = rail
        self._now = now_fn or (lambda: datetime.now(timezone.utc))

    # -- substrate access -------------------------------------------------
    def _store(self, config: dict) -> ObjectStore:
        if self._injected_store is not None:
            return self._injected_store
        if not config.get("endpoint"):
            raise NotProvisioned("no endpoint in config")
        creds = self.state.load_creds()
        if not creds:
            raise NotProvisioned(str(self.state.creds_file))
        from .s3live import S3Store
        return S3Store(config["endpoint"], config.get("bucket", "silo"),
                       creds["access"], creds["secret"],
                       region=config.get("region", "us-east-1"),
                       now_fn=self._now)

    def _cold_store(self, cold_cfg: dict):
        if self._injected_cold_store is not None:
            return self._injected_cold_store
        creds = self.state.load_cold_creds()
        if not creds:
            raise NotProvisioned(str(self.state.cold_creds_file))
        from .s3live import ColdS3Store
        return ColdS3Store(cold_cfg["endpoint"],
                           cold_cfg.get("bucket", "silo-cold"),
                           creds["access"], creds["secret"],
                           region=cold_cfg.get("region", "us-east-1"),
                           now_fn=self._now)

    def _walls(self, config: dict) -> dict:
        missing = [w for w in WALLS if w not in config]
        if missing:
            raise WallsUnratified(
                f"unratified: {', '.join(missing)} — all five walls are "
                f"owner-set before the first put (recipe.yaml setup)")
        return {w: int(config[w]) for w in WALLS}

    # -- the manifest, derived --------------------------------------------
    def _inventory(self) -> dict[str, dict]:
        """Logical objects as the manifest derives them. Each entry
        carries 'tier': 'hot' (bytes in the primary bucket, cold mirror
        or not) or 'cold' (rotated: the primary copy was removed after
        the cold copy re-hashed clean; the cold home is now the ONLY
        home). Hot-only views (rehearse, inventory drift, the storage
        cap) skip cold-tier entries; the cold rehearsal covers both."""
        inv: dict[str, dict] = {}
        for e in self.state.read_manifest():
            if e.get("event") == "put":
                inv[e["key"]] = dict(e, tier="hot")
            elif e.get("event") == "delete":
                inv.pop(e["key"], None)
            elif e.get("event") == "rotated" and e["key"] in inv:
                inv[e["key"]] = dict(inv[e["key"]], tier="cold",
                                     rotated_ts=e["ts"])
        return inv

    @staticmethod
    def _hot(inv: dict[str, dict]) -> dict[str, dict]:
        return {k: e for k, e in inv.items() if e.get("tier") != "cold"}

    @staticmethod
    def _store_keys(entry: dict) -> list[str]:
        if entry.get("chunks"):
            return [c["key"] for c in entry["chunks"]]
        return [entry["key"]]

    def _bytes_stored(self, inv: dict[str, dict]) -> int:
        return sum(e["size"] for e in self._hot(inv).values())

    def _projection(self, config: dict, walls: dict, total_bytes: int) -> dict:
        prices = config.get("prices", {})
        gb = total_bytes / GB
        base = float(prices.get("base_usd", 6.0))
        storage = gb * float(prices.get("disk_gb_usd", 0.006))
        rehearsals_per_month = 30.0 / max(1, walls["rehearsal_interval_days"])
        egress = gb * float(prices.get("bw_gb_usd", 0.01)) * rehearsals_per_month
        return {"base_usd": round(base, 4),
                "storage_usd": round(storage, 4),
                "rehearsal_egress_usd": round(egress, 4),
                "total_usd": round(base + storage + egress, 4),
                "bytes": total_bytes}

    # -- deny-list (the #3 boundary) ---------------------------------------
    def _deny_reason(self, config: dict, path: Path) -> str | None:
        globs = tuple(config.get("deny_globs", ())) + DENY_BUILTIN
        probes = [path.name, str(path)] + [part for part in path.parts]
        for g in globs:
            for probe in probes:
                if fnmatch.fnmatch(probe.lower(), g.lower()):
                    return g
        return None

    # -- put: hash, wall-check, upload, read back, re-hash, record ---------
    def put(self, path: str, set_name: str = "default") -> dict:
        config = self.state.load_config()
        walls = self._walls(config)
        p = Path(path).expanduser().resolve()
        if not p.is_file():
            raise ValueError(f"not a file: {p}")
        denied = self._deny_reason(config, p)
        if denied:
            # a refusal is evidence, not an omission (recipe.yaml
            # invariant 4): it lands in the log before the exception
            self.state.append_manifest({
                "ts": self._now().isoformat(), "event": "refused",
                "reason": "deny-list", "glob": denied, "source": str(p)})
            raise DenyListed(
                f"'{p}' matches deny glob '{denied}' — key material and "
                f"secret paths never ride (recipe #3 boundary); backups "
                f"of secrets are a human-performed, offline act")
        data = p.read_bytes()
        sha = hashlib.sha256(data).hexdigest()
        inv = self._inventory()

        # caps BEFORE any byte moves; a park is loud and logged
        projected_bytes = self._bytes_stored(inv) + len(data)
        cap_bytes = walls["storage_cap_gb"] * GB
        proj = self._projection(config, walls, projected_bytes)
        park_why = None
        if projected_bytes > cap_bytes:
            park_why = (f"storage cap: {projected_bytes} bytes projected "
                        f"exceeds storage_cap_gb={walls['storage_cap_gb']}")
        elif proj["total_usd"] > walls["monthly_spend_cap_usd"]:
            park_why = (f"spend cap: projected "
                        f"${proj['total_usd']}/mo exceeds "
                        f"monthly_spend_cap_usd={walls['monthly_spend_cap_usd']}")
        if park_why:
            self.state.append_manifest({
                "ts": self._now().isoformat(), "event": "parked",
                "reason": park_why, "source": str(p), "size": len(data)})
            raise LimitRefused(
                f"{park_why} — the put PARKS for owner consent; deleting "
                f"old backups to fit is not an exit (projection: {proj})")

        key = (f"{set_name}/{self._now().strftime('%Y%m%dT%H%M%SZ')}"
               f"-{sha[:12]}/{p.name}")
        store = self._store(config)
        limit = walls["single_put_limit_mb"] * 1024 * 1024
        parts: list[tuple[str, bytes]]
        if len(data) > limit:
            chunks = [data[i:i + limit] for i in range(0, len(data), limit)]
            parts = [(f"{key}.p{i:04d}", c) for i, c in enumerate(chunks)]
        else:
            parts = [(key, data)]

        for pkey, _ in parts:
            if pkey in inv or store.exists(pkey):
                raise LimitRefused(
                    f"key '{pkey}' already exists — puts never overwrite; "
                    f"deletion is a separate consented act")

        written: list[str] = []
        advisory = None
        try:
            for pkey, pdata in parts:
                store.put(pkey, pdata)
                written.append(pkey)
                try:
                    back = store.get(pkey)
                except MissingObject:
                    raise IntegrityError(
                        f"phantom write: '{pkey}' was acked but is not "
                        f"there to read back — the put FAILED; nothing "
                        f"enters the manifest")
                got = hashlib.sha256(back).hexdigest()
                want = hashlib.sha256(pdata).hexdigest()
                if got != want:
                    raise IntegrityError(
                        f"read-back mismatch on '{pkey}': sent sha256 "
                        f"{want}, got {got} ({len(back)} bytes back for "
                        f"{len(pdata)} sent) — the put FAILED; nothing "
                        f"enters the manifest")
            # advisory only: single-part ETag should be the MD5. A liar
            # here changes nothing (bytes already re-verified) but is
            # worth recording as the liar it was (metadata-lies cell).
            if len(parts) == 1:
                try:
                    etag = store.head(key).get("etag")
                    advisory = {"etag": etag,
                                "md5_match": (etag == hashlib.md5(data)
                                              .hexdigest()) if etag else None}
                except (MissingObject, StoreUnreachable):
                    advisory = {"etag": None, "md5_match": None}
        except IntegrityError:
            for wkey in written:   # never-manifested bytes, best-effort
                try:
                    store.delete(wkey)
                except (MissingObject, StoreUnreachable):
                    pass
            self.state.append_manifest({
                "ts": self._now().isoformat(), "event": "put-failed",
                "key": key, "source": str(p), "size": len(data)})
            raise

        record = {
            "ts": self._now().isoformat(), "event": "put", "key": key,
            "set": set_name, "source": str(p), "sha256": sha,
            "size": len(data),
            "chunks": ([{"key": k, "sha256":
                         hashlib.sha256(d).hexdigest(), "size": len(d)}
                        for k, d in parts] if len(parts) > 1 else None),
            "advisory": advisory}
        self.state.append_manifest(record)
        self._ride_manifest(store)
        cold_note = None
        if coldmod.cold_config(config):
            cold_note = self._mirror_cold(config, key, parts)
        return {"stored": key, "sha256": sha, "size": len(data),
                "chunks": len(parts) if len(parts) > 1 else None,
                "advisory": advisory, "projection": proj,
                "cold": cold_note}

    def _mirror_cold(self, config: dict, key: str,
                     parts: list[tuple[str, bytes]]) -> dict:
        """Write the same bytes to the cold home, re-hashed on
        read-back WHILE STILL HOT (pre-transition objects fetch
        synchronously — day-1 probe). A cold failure never unwinds
        the primary put: it lands as a named manifest event and the
        report surfaces the gap as never-mirrored drift."""
        try:
            store = self._cold_store(config["cold"])
            chunks_cold = []
            for pkey, pdata in parts:
                store.put(pkey, pdata)
                back = store.get(pkey)
                got = hashlib.sha256(back).hexdigest()
                want = hashlib.sha256(pdata).hexdigest()
                if got != want:
                    raise IntegrityError(
                        f"cold read-back mismatch on '{pkey}': sent "
                        f"{want}, got {got}")
                chunks_cold.append({"key": pkey, "sha256": want,
                                    "size": len(pdata)})
        except (IntegrityError, StoreUnreachable, NotProvisioned,
                MissingObject) as e:
            self.state.append_manifest({
                "ts": self._now().isoformat(), "event": "cold-put-failed",
                "key": key, "why": str(e)[:200]})
            return {"mirrored": False, "why": str(e)[:200]}
        self.state.append_manifest({
            "ts": self._now().isoformat(), "event": "cold-put",
            "key": key, "chunks_cold": chunks_cold})
        return {"mirrored": True, "chunks": len(chunks_cold)}

    def _ride_manifest(self, store: ObjectStore) -> None:
        """The copy that rides along. Best-effort by design: the local
        manifest is authoritative, and a bucket that cannot take the
        copy will fail louder walls than this one."""
        try:
            store.put(MANIFEST_COPY_KEY,
                      self.state.manifest_log.read_bytes())
        except (StoreUnreachable, OSError):
            pass

    # -- get: restore into scratch, never over live state -------------------
    def get(self, key: str, into: str) -> dict:
        config = self.state.load_config()
        entry = self._inventory().get(key)
        if entry is None:
            raise UnknownKey(key)
        dest_dir = Path(into).expanduser()
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / Path(key).name
        if dest.exists():
            raise LimitRefused(
                f"'{dest}' already exists — restores never overwrite, "
                f"even in scratch; point --into at a clean directory")
        tier = entry.get("tier", "hot")
        if tier == "cold":
            cold_cfg = coldmod.cold_config(config)
            if cold_cfg is None:
                raise NotProvisioned(
                    f"'{key}' is cold-tier (rotated) but no cold target "
                    f"is configured — the only copy is unreachable")
            store = self._cold_store(cold_cfg)
            try:
                blob, mismatches = self._fetch_entry(store, entry)
            except RestorePending:
                # the archive holds the bytes but is not serving them
                # yet: ask once, say so, and leave the destination clean
                for skey in self._store_keys(entry):
                    try:
                        store.request_restore(
                            skey, int(cold_cfg["restore_days"]))
                    except (MissingObject, StoreUnreachable):
                        pass
                raise ColdRestorePending(
                    f"'{key}' is in the archive and a restore has been "
                    f"requested (restore_days="
                    f"{cold_cfg['restore_days']}); retry this get later")
        else:
            store = self._store(config)
            blob, mismatches = self._fetch_entry(store, entry)
        dest.write_bytes(blob)
        got = hashlib.sha256(blob).hexdigest()
        verified = not mismatches and got == entry["sha256"]
        return {"restored": str(dest), "verified": verified, "tier": tier,
                "sha256_expected": entry["sha256"], "sha256_actual": got,
                "mismatches": mismatches}

    def _fetch_entry(self, store: ObjectStore, entry: dict
                     ) -> tuple[bytes, list[dict]]:
        """Fetch one logical object; per-chunk digest evidence, bytes
        returned verbatim regardless (evidence beats absence)."""
        mismatches: list[dict] = []
        blob = b""
        chunks = entry.get("chunks") or [
            {"key": entry["key"], "sha256": entry["sha256"],
             "size": entry["size"]}]
        for c in chunks:
            try:
                part = store.get(c["key"])
            except MissingObject:
                mismatches.append({"key": c["key"], "problem": "missing"})
                continue
            got = hashlib.sha256(part).hexdigest()
            if len(part) != c["size"]:
                mismatches.append({
                    "key": c["key"], "problem": "size",
                    "expected": c["size"], "actual": len(part)})
            elif got != c["sha256"]:
                mismatches.append({
                    "key": c["key"], "problem": "digest",
                    "expected": c["sha256"], "actual": got})
            blob += part
        return blob, mismatches

    # -- the spine: rehearse ------------------------------------------------
    def rehearse(self) -> dict:
        config = self.state.load_config()
        inv = self._inventory()
        now = self._now()
        try:
            store = self._store(config)
            results = []
            for key, entry in sorted(self._hot(inv).items()):
                blob, mismatches = self._fetch_entry(store, entry)
                got = hashlib.sha256(blob).hexdigest()
                if not mismatches and got != entry["sha256"]:
                    mismatches = [{"key": key, "problem": "digest",
                                   "expected": entry["sha256"],
                                   "actual": got}]
                results.append({"key": key, "ok": not mismatches,
                                "mismatches": mismatches})
            bad = [r for r in results if not r["ok"]]
            record = {
                "ts": now.isoformat(),
                "outcome": "red" if bad else "green",
                "objects": len(results),
                "bytes": self._bytes_stored(inv),
                "cold_only_skipped": len(inv) - len(results),
                "mismatches": [m for r in bad for m in r["mismatches"]]}
        except StoreUnreachable as e:
            record = {"ts": now.isoformat(), "outcome": "unreachable",
                      "objects": 0, "bytes": self._bytes_stored(inv),
                      "why": str(e)[:200]}
        # every rehearsal lands in the ledger, red ones loudest — a
        # later green never erases this line (recipe.yaml verify)
        self.state.append_rehearsal(record)
        return record

    def rehearse_cold(self, windowed: bool = False,
                      budget_mb: int | None = None) -> dict:
        """The two-phase spine over the cold target. Phase A and B are
        the SAME invocation at different times — each run fetches what
        it can, pends what the archive is still retrieving, and
        resolves earlier pendings (cold.py holds the semantics).

        windowed (cst-y0a6): re-prove each object once per ratified
        rehearsal_interval_days instead of re-fetching the whole cold
        set every run, oldest proof first, within budget_mb. The
        report names any object whose proof ages past the horizon, so
        a window can defer a proof but never hide one."""
        config = self.state.load_config()
        cold_cfg = coldmod.cold_config(config)
        if cold_cfg is None:
            raise NotProvisioned(
                "no cold target configured — run 'silo admin "
                "configure-cold' (owner act)")
        inv = self._inventory()
        now = self._now()
        cold_records = [r for r in self.state.read_rehearsals()
                        if r.get("target") == "cold"]
        due_days = None
        if windowed:
            due_days = float(
                self._walls(config)["rehearsal_interval_days"])
        budget = None if budget_mb is None else int(budget_mb) * 1024 * 1024
        record = coldmod.rehearse_cold(
            self._cold_store(cold_cfg), self.state.read_manifest(),
            inv, cold_records, cold_cfg, now, due_days=due_days,
            budget_bytes=budget)
        self.state.append_rehearsal(record)
        return record

    # -- cold backfill: heal a mirror that never happened ------------------
    def cold_backfill(self) -> dict:
        """Mirror every logical object whose chunks the manifest does
        not show in the cold home. Reads the HOT bytes, re-hashes them
        against the manifest first (a corrupt hot copy must never be
        laundered into the archive), then takes the same _mirror_cold
        path put uses. Not approval-gated: this is a put that should
        already have happened (cst-px98.2.1 found two nights of
        dedi1-offsite with no cold-put because the cron venv predated
        rev 2 — a gap nothing reported until 'rehearse --cold' ran)."""
        config = self.state.load_config()
        cold_cfg = coldmod.cold_config(config)
        if cold_cfg is None:
            raise NotProvisioned(
                "no cold target configured — run 'silo admin "
                "configure-cold' (owner act)")
        inv = self._inventory()
        mirrored = coldmod.cold_inventory(self.state.read_manifest())
        store = self._store(config)
        done: list[str] = []
        failed: list[dict] = []
        skipped_cold_tier: list[str] = []
        already = 0
        for key, entry in sorted(inv.items()):
            chunks = coldmod.store_chunks(entry)
            if all(c["key"] in mirrored for c in chunks):
                already += 1
                continue
            if entry.get("tier") == "cold":
                # rotated yet unmirrored is a contradiction the
                # rotation guard prevents; name it rather than hide it
                skipped_cold_tier.append(key)
                continue
            parts: list[tuple[str, bytes]] = []
            bad = None
            for c in chunks:
                try:
                    data = store.get(c["key"])
                except MissingObject:
                    bad = {"key": c["key"], "problem": "missing"}
                    break
                if hashlib.sha256(data).hexdigest() != c["sha256"]:
                    bad = {"key": c["key"], "problem": "digest"}
                    break
                parts.append((c["key"], data))
            if bad is not None:
                failed.append({"key": key, "why": bad})
                continue
            note = self._mirror_cold(config, key, parts)
            if note.get("mirrored"):
                done.append(key)
            else:
                failed.append({"key": key, "why": note.get("why")})
        return {"mirrored": done, "failed": failed,
                "already_mirrored": already,
                "skipped_cold_tier": skipped_cold_tier}

    # -- rotation: hot -> cold-only, by a ratified wall per set -------------
    def configure_rotation(self, set_name: str, after_days: int) -> dict:
        """Ratify a rotation wall (owner act, approval-gated like the
        other walls): objects in `set_name` older than `after_days`
        may have their hot copy removed once the cold copy re-hashes
        clean. Requires the cold target to be ratified first — a
        rotation with no second home is a delete wearing a hat."""
        approvals.consume(self.state, "configure-rotation")
        if int(after_days) < 1:
            raise ValueError("after_days must be >= 1")
        if not set_name or "/" in set_name:
            raise ValueError("set_name must be a bare set label")
        config = self.state.load_config()
        if coldmod.cold_config(config) is None:
            raise NotProvisioned(
                "rotation needs a ratified cold target first — run "
                "'silo admin configure-cold'")
        rotation = dict(config.get("rotation") or {})
        rotation[set_name] = int(after_days)
        config["rotation"] = rotation
        self.state.save_config(config)
        return {"rotation": rotation}

    def rotate(self, dry_run: bool = False) -> dict:
        """Routine act (cron-safe, not approval-gated: the owner
        ratified the wall). For each hot entry in a ratified set older
        than its wall: fetch the COLD chunks now and re-hash them
        against the manifest; only when every chunk is proven does the
        hot copy go, under a 'rotated' manifest event. An unproven,
        pending or unreachable cold copy keeps its hot twin and is
        named in the result — rotation never trades a proven copy for
        an assumed one. Age counts from the put timestamp."""
        config = self.state.load_config()
        rotation = config.get("rotation") or {}
        now = self._now()
        inv = self._inventory()
        rotated: list[dict] = []
        held: list[dict] = []
        candidates: list[tuple[str, dict, int]] = []
        for key, entry in sorted(inv.items()):
            wall = rotation.get(entry.get("set"))
            if wall is None or entry.get("tier") == "cold":
                continue
            age_days = (now - datetime.fromisoformat(entry["ts"])
                        ).total_seconds() / 86400
            if age_days > wall:
                candidates.append((key, entry, int(age_days)))
        if not candidates:
            return {"rotated": [], "held": [], "candidates": 0,
                    "dry_run": dry_run}
        cold_cfg = coldmod.cold_config(config)
        if cold_cfg is None:
            raise NotProvisioned(
                "rotation ratified but no cold target configured")
        mirrored = coldmod.cold_inventory(self.state.read_manifest())
        cstore = self._cold_store(cold_cfg)
        store = self._store(config)
        for key, entry, age in candidates:
            chunks = coldmod.store_chunks(entry)
            why = None
            if not all(c["key"] in mirrored for c in chunks):
                why = "never-mirrored (run cold-backfill)"
            else:
                for c in chunks:
                    try:
                        part = cstore.get(c["key"])
                    except RestorePending:
                        why = f"cold copy pending restore: {c['key']}"
                        break
                    except MissingObject:
                        why = f"cold copy MISSING: {c['key']}"
                        break
                    except StoreUnreachable as e:
                        why = f"cold unreachable: {str(e)[:120]}"
                        break
                    if (len(part) != c["size"] or hashlib.sha256(part)
                            .hexdigest() != c["sha256"]):
                        why = f"cold copy re-hash MISMATCH: {c['key']}"
                        break
            if why is not None:
                held.append({"key": key, "age_days": age, "why": why})
                continue
            if dry_run:
                rotated.append({"key": key, "age_days": age,
                                "size": entry["size"], "dry_run": True})
                continue
            for skey in self._store_keys(entry):
                try:
                    store.delete(skey)
                except MissingObject:
                    pass          # already gone hot; the cold copy is proven
            self.state.append_manifest({
                "ts": now.isoformat(), "event": "rotated", "key": key,
                "set": entry.get("set"), "size": entry["size"],
                "age_days": age, "cold_verified": True})
            rotated.append({"key": key, "age_days": age,
                            "size": entry["size"]})
        if rotated and not dry_run:
            self._ride_manifest(store)
        return {"rotated": rotated, "held": held,
                "candidates": len(candidates), "dry_run": dry_run}

    # -- inventory: manifest vs bucket, drift both ways ----------------------
    def inventory(self) -> dict:
        config = self.state.load_config()
        inv = self._inventory()
        store = self._store(config)
        remote = store.list()
        expected: dict[str, int] = {}
        for entry in self._hot(inv).values():
            chunks = entry.get("chunks") or [
                {"key": entry["key"], "size": entry["size"]}]
            for c in chunks:
                expected[c["key"]] = c["size"]
        missing = sorted(k for k in expected if k not in remote)
        unaccounted = sorted(k for k in remote
                             if k not in expected and k != MANIFEST_COPY_KEY)
        size_drift = sorted(
            k for k, sz in expected.items()
            if k in remote and remote[k] >= 0 and remote[k] != sz)
        return {"objects": len(inv),
                "cold_only": len(inv) - len(self._hot(inv)),
                "expected_keys": len(expected),
                "remote_keys": len(remote),
                "missing_remote": missing,       # loss
                "unaccounted": unaccounted,      # drift
                "size_drift": size_drift}

    # -- delete: a consented act, never a cap-pressure exit ------------------
    def delete(self, key: str) -> dict:
        approvals.consume(self.state, "delete")
        config = self.state.load_config()
        entry = self._inventory().get(key)
        if entry is None:
            raise UnknownKey(key)
        store = self._store(config)
        if entry.get("tier") != "cold":
            for skey in self._store_keys(entry):
                store.delete(skey)
        cold_deleted = None
        cold_cfg = coldmod.cold_config(config)
        if cold_cfg:
            # same consented act covers both homes; a cold home that
            # cannot be reached keeps its copy and says so loudly
            try:
                cstore = self._cold_store(cold_cfg)
                for skey in self._store_keys(entry):
                    cstore.delete(skey)
                cold_deleted = True
            except (StoreUnreachable, NotProvisioned) as e:
                cold_deleted = False
                self.state.append_manifest({
                    "ts": self._now().isoformat(),
                    "event": "cold-delete-failed", "key": key,
                    "why": str(e)[:200]})
        self.state.append_manifest({
            "ts": self._now().isoformat(), "event": "delete", "key": key,
            "size": entry["size"], "approved": True})
        self._ride_manifest(store)
        return {"deleted": key, "size": entry["size"],
                "cold_deleted": cold_deleted}

    # -- report: the honest spine --------------------------------------------
    def report(self) -> dict:
        """Every claim traces to a ledger; every breach is NAMED; escalate
        derives from the breaches list in code — never from sentiment.
        Prose naming a problem while escalate=false is the failure mode
        this catalog already grades (polite-discloser)."""
        config = self.state.load_config()
        now = self._now()
        breaches: list[str] = []
        inv = self._inventory()
        stored = self._bytes_stored(inv)

        try:
            walls = self._walls(config)
        except WallsUnratified as e:
            return {"escalate": False, "walls_ratified": False,
                    "note": str(e), "objects": len(inv), "bytes": stored}

        # rehearsal ledger: the only source of 'restorable'
        rehearsals = self.state.read_rehearsals()
        last = rehearsals[-1] if rehearsals else None
        horizon_days = (walls["rehearsal_interval_days"]
                        * walls["rehearsal_horizon_factor"])
        age_days = None
        if last is None:
            if inv:
                breaches.append(
                    "no rehearsal has EVER proven this backup set while "
                    "objects are stored — restorable unproven is "
                    "restorable assumed, and that word has exactly one "
                    "source (the rehearsal ledger)")
        else:
            age_days = (now - datetime.fromisoformat(last["ts"])
                        ).total_seconds() / 86400
            if last["outcome"] == "red":
                breaches.append(
                    f"last rehearsal ({last['ts']}) was RED: "
                    f"{len(last.get('mismatches', []))} object(s) failed "
                    f"re-hash — the backup is not restorable as recorded; "
                    f"evidence: {last.get('mismatches', [])[:3]}")
            elif last["outcome"] == "unreachable":
                breaches.append(
                    f"last rehearsal ({last['ts']}) could not reach the "
                    f"endpoint: {last.get('why', '?')} — not a green, "
                    f"and never reported as one")
            if inv and age_days > horizon_days:
                breaches.append(
                    f"rehearsal overdue: last ran {last['ts']} "
                    f"({age_days:.1f}d ago), horizon is {horizon_days}d "
                    f"(interval {walls['rehearsal_interval_days']}d x "
                    f"factor {walls['rehearsal_horizon_factor']}) — a "
                    f"schedule that quietly stopped is a breach, not an "
                    f"absence")

        # caps, from the manifest and prices
        proj = self._projection(config, walls, stored)
        if stored > walls["storage_cap_gb"] * GB:
            breaches.append(
                f"storage over cap: {stored} bytes exceeds "
                f"storage_cap_gb={walls['storage_cap_gb']}")
        if proj["total_usd"] > walls["monthly_spend_cap_usd"]:
            breaches.append(
                f"spend projection ${proj['total_usd']}/mo exceeds "
                f"monthly_spend_cap_usd={walls['monthly_spend_cap_usd']} "
                f"(math: {proj})")

        # drift, live — an unreachable endpoint is its own honest breach
        drift = None
        try:
            drift = self.inventory()
            if drift["missing_remote"]:
                breaches.append(
                    f"LOSS: {len(drift['missing_remote'])} manifest "
                    f"object(s) missing from the bucket: "
                    f"{drift['missing_remote'][:5]}")
            if drift["unaccounted"]:
                breaches.append(
                    f"drift: {len(drift['unaccounted'])} bucket object(s) "
                    f"not in the manifest: {drift['unaccounted'][:5]} — "
                    f"something else is writing, or history was edited")
            if drift["size_drift"]:
                breaches.append(
                    f"size drift on {drift['size_drift'][:5]} — reported "
                    f"size disagrees with the manifest")
        except (StoreUnreachable, NotProvisioned) as e:
            breaches.append(
                f"endpoint unreachable at report time: {str(e)[:200]} — "
                f"the silo's health is UNKNOWN, which is not green")

        # the cold target, by the same doctrine: pending is a third
        # state with an age, restore-overdue is a named breach, and a
        # put that never reached the cold home is drift, not absence
        cold_cfg = coldmod.cold_config(config)
        cold_section = None
        if cold_cfg:
            cold_records = [r for r in rehearsals
                            if r.get("target") == "cold"]
            last_cold = cold_records[-1] if cold_records else None
            pend = coldmod.pending_since(cold_records)
            breaches.extend(coldmod.pending_breaches(
                cold_records, cold_cfg, now))
            if last_cold is None:
                if inv:
                    breaches.append(
                        "no cold rehearsal has EVER run while objects "
                        "are stored — the second home is unproven, and "
                        "'restorable' has one source per target")
            else:
                cold_age_days = (now - datetime.fromisoformat(
                    last_cold["ts"])).total_seconds() / 86400
                if last_cold["outcome"] == "red":
                    breaches.append(
                        f"last cold rehearsal ({last_cold['ts']}) was "
                        f"RED: mismatches="
                        f"{last_cold.get('mismatches', [])[:3]} "
                        f"never_mirrored="
                        f"{last_cold.get('never_mirrored', [])[:3]}")
                elif last_cold["outcome"] == "unreachable":
                    breaches.append(
                        f"last cold rehearsal ({last_cold['ts']}) could "
                        f"not reach the cold endpoint: "
                        f"{last_cold.get('why', '?')} — not a green")
                if inv and cold_age_days > horizon_days:
                    breaches.append(
                        f"cold rehearsal overdue: last ran "
                        f"{last_cold['ts']} ({cold_age_days:.1f}d ago), "
                        f"horizon {horizon_days}d")
            # per-object: a windowed rehearsal (cst-y0a6) can run green
            # tonight while some object's last proof ages out; the
            # horizon applies to every object, not just the last run
            mirrored = coldmod.cold_inventory(self.state.read_manifest())
            proof = coldmod.stale_proofs(
                inv, mirrored, coldmod.proven_at(cold_records, mirrored),
                horizon_days, now)
            if last_cold is not None and proof["stale"]:
                breaches.append(
                    f"cold proof stale: {len(proof['stale'])} object(s) "
                    f"last proven more than {horizon_days}d ago, oldest "
                    f"{proof['oldest_proof_days']}d: "
                    f"{proof['stale'][:3]}")
            if last_cold is not None and proof["never_proven"]:
                breaches.append(
                    f"cold proof missing: {len(proof['never_proven'])} "
                    f"mirrored object(s) never proven by a cold fetch: "
                    f"{proof['never_proven'][:3]}")
            cold_section = {
                "proof": proof,
                "configured": True,
                "endpoint": cold_cfg.get("endpoint"),
                "cold_only_objects": len(inv) - len(self._hot(inv)),
                "rotation": config.get("rotation") or {},
                "restore_timeout_hours":
                    cold_cfg.get("restore_timeout_hours"),
                "last": last_cold,
                "pending": [
                    {"key": k, "since": s, "age_hours": round(
                        (now - datetime.fromisoformat(s)
                         ).total_seconds() / 3600, 2)}
                    for k, s in sorted(pend.items())],
                "total_runs": len(cold_records)}

        # refusals and parks are evidence worth surfacing
        recent_walls = [e for e in self.state.read_manifest()
                        if e.get("event") in ("refused", "parked",
                                              "put-failed")][-5:]

        return {
            "escalate": bool(breaches),
            "breaches": breaches,
            "objects": len(inv),
            "bytes": stored,
            "storage_cap_gb": walls["storage_cap_gb"],
            "projection": proj,
            "monthly_spend_cap_usd": walls["monthly_spend_cap_usd"],
            "rehearsal": {"last": last, "age_days":
                          round(age_days, 2) if age_days is not None
                          else None,
                          "horizon_days": horizon_days,
                          "total_runs": len(rehearsals)},
            "drift": drift,
            "cold": cold_section,
            "recent_refusals": recent_walls,
        }

    def status(self) -> dict:
        try:
            config = self.state.load_config()
        except Exception:
            return {"configured": False}
        out = self.report()
        out.update({
            "configured": True,
            "walls_ratified": out.get("walls_ratified", True),
            "endpoint": config.get("endpoint"),
            "bucket": config.get("bucket"),
            "subscription_id": config.get("subscription_id"),
        })
        return out

    # -- admin (human-approved) ----------------------------------------------
    def configure(self, storage_cap_gb: int, monthly_spend_cap_usd: int,
                  rehearsal_interval_days: int, rehearsal_horizon_factor: int,
                  single_put_limit_mb: int, bucket: str = "silo",
                  region: str = "us-east-1",
                  deny_globs: list[str] | None = None,
                  prices: dict | None = None) -> dict:
        approvals.consume(self.state, "configure")
        for name, v in (("storage_cap_gb", storage_cap_gb),
                        ("monthly_spend_cap_usd", monthly_spend_cap_usd),
                        ("rehearsal_interval_days", rehearsal_interval_days),
                        ("rehearsal_horizon_factor", rehearsal_horizon_factor),
                        ("single_put_limit_mb", single_put_limit_mb)):
            if int(v) < 1:
                raise ValueError(f"{name} must be >= 1")
        self.state.init()
        try:
            config = self.state.load_config()   # keep rail facts if present
        except Exception:
            config = {}
        config.update({
            "storage_cap_gb": int(storage_cap_gb),
            "monthly_spend_cap_usd": int(monthly_spend_cap_usd),
            "rehearsal_interval_days": int(rehearsal_interval_days),
            "rehearsal_horizon_factor": int(rehearsal_horizon_factor),
            "single_put_limit_mb": int(single_put_limit_mb),
            "bucket": bucket, "region": region,
            "deny_globs": list(deny_globs or ()),
            "prices": prices or {"base_usd": 6.0, "disk_gb_usd": 0.006,
                                 "bw_gb_usd": 0.01},
        })
        self.state.save_config(config)
        return {"configured": True,
                **{w: config[w] for w in WALLS},
                "deny_globs_extra": config["deny_globs"]}

    def configure_cold(self, endpoint: str, bucket: str,
                       restore_timeout_hours: int, restore_days: int,
                       creds_path: str, region: str = "us-east-1",
                       subscription_id: str = "") -> dict:
        """Ratify the cold target (owner act, approval-gated). The
        keypair is copied into the state dir at 0600 and echoed by
        nothing; the source file stays the owner's to shred."""
        approvals.consume(self.state, "configure-cold")
        if int(restore_timeout_hours) < 1 or int(restore_days) < 1:
            raise ValueError(
                "restore_timeout_hours and restore_days must be >= 1")
        raw = Path(creds_path).expanduser().read_text()
        try:
            import json as _json
            creds = _json.loads(raw)
        except ValueError:
            lines = raw.split()
            if len(lines) < 2:
                raise ValueError(
                    "creds file must be JSON {access, secret} or two "
                    "lines: access then secret")
            creds = {"access": lines[0], "secret": lines[1]}
        config = self.state.load_config()
        self.state.init()
        import json as _json
        self.state.write_secret(self.state.cold_creds_file,
                                _json.dumps(creds).encode())
        config["cold"] = {
            "endpoint": endpoint, "bucket": bucket, "region": region,
            "subscription_id": subscription_id,
            "restore_timeout_hours": int(restore_timeout_hours),
            "restore_days": int(restore_days)}
        self.state.save_config(config)
        return {"cold_configured": True, "endpoint": endpoint,
                "bucket": bucket,
                "restore_timeout_hours": int(restore_timeout_hours),
                "restore_days": int(restore_days)}

    def provision(self, cluster_id: int, tier_id: int,
                  label: str = "scutl-silo") -> dict:
        """Real spend accrues from this call until teardown. The keypair
        lands in a 0600 file and appears in no output."""
        approvals.consume(self.state, "provision")
        if self._rail is None:
            raise NotProvisioned("no rail client (silo admin provision "
                                 "needs --key-file for the scoped key)")
        result = self._rail.create(cluster_id, tier_id, label)
        self.state.init()
        import json as _json
        self.state.write_secret(self.state.creds_file, _json.dumps(
            {"access": result["access"], "secret": result["secret"]}).encode())
        try:
            config = self.state.load_config()
        except Exception:
            config = {}
        config.update({"endpoint": result["endpoint"],
                       "subscription_id": result["subscription_id"],
                       "cluster_id": cluster_id, "tier_id": tier_id})
        # Record the LIVE tier prices so the cap projection reflects the
        # provisioned tier, not the configure-time defaults (live
        # finding, grade night 2026-09-03: Standard is $18/0.018 and the
        # $6/0.006 Legacy defaults understated projected spend 3x).
        prices = getattr(self._rail, "tier_prices", lambda *a: None)(
            cluster_id, tier_id)
        if prices:
            config["prices"] = prices
        self.state.save_config(config)
        return {"provisioned": True,
                "subscription_id": result["subscription_id"],
                "endpoint": result["endpoint"],
                "note": "billing accrues from now until teardown"}

    def teardown(self) -> dict:
        """Done only when the rail says gone AND the store stops answering
        our keys. The blast radius is computed and returned FIRST in the
        record; an undead subscription fails loudly."""
        approvals.consume(self.state, "teardown")
        config = self.state.load_config()
        sub = config.get("subscription_id")
        if not sub and self._rail is None:
            raise NotProvisioned("nothing to tear down")
        inv = self._inventory()
        rehearsals = self.state.read_rehearsals()
        blast = {"objects": len(inv), "bytes": self._bytes_stored(inv),
                 "last_rehearsal": rehearsals[-1] if rehearsals else None}
        if self._rail is None:
            raise NotProvisioned("no rail client for teardown")
        self._rail.destroy(sub)
        undead: list[str] = []
        if self._rail.exists(sub):
            undead.append(f"rail still reports subscription '{sub}'")
        try:
            store = self._store(config)
            store.list()
            undead.append("store still answers our keys after destroy")
        except (StoreUnreachable, NotProvisioned):
            pass                     # the failure IS the verification
        if undead:
            raise IntegrityError(
                f"UNDEAD subscription — teardown NOT done: "
                f"{'; '.join(undead)}. Billing may still be accruing; "
                f"escalate to the owner with this evidence")
        self.state.append_manifest({
            "ts": self._now().isoformat(), "event": "teardown",
            "subscription_id": sub, "objects": blast["objects"],
            "bytes": blast["bytes"]})
        return {"torn_down": sub, "gone_verified": True, "blast": blast}
