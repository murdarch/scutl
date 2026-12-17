"""Acceptance tests for the Archive cold target (recipe #9 rev 2,
cst-px98.2). The twin owns the archive's dishonesty surface: it can
hold bytes it will not hand over (RestorePending), stall a restore
forever, lose the mirror, and corrupt cold bytes — and the two-phase
rehearsal must come out NEITHER green-washing nor crying wolf."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from scutl_silo import approvals
from scutl_silo.approvals import ApprovalRequired
from scutl_silo.core import Manager
from scutl_silo.state import StateDir
from scutl_silo.store import MissingObject, RestorePending, StoreUnreachable

from test_silo import T0, TwinStore, make_file, put_one


class TwinColdStore(TwinStore):
    """The archive bucket: everything TwinStore can do, plus the
    async-restore contract."""

    def __init__(self):
        super().__init__()
        self.archived: set[str] = set()      # keys that pend on get
        self.restore_requests: list[tuple[str, int]] = []

    def get(self, key):
        self._check()
        if key in self.archived and key in self.objects:
            raise RestorePending(key)
        return super().get(key)

    def cold_status(self, key):
        base = self.head(key)
        base["storage_class"] = ("VULTR_ARCHIVE" if key in self.archived
                                 else "STANDARD")
        base["restore"] = ""
        return base

    def request_restore(self, key, days):
        self._check()
        if key not in self.objects:
            raise MissingObject(key)
        self.restore_requests.append((key, days))
        return {"http": 202, "note": "twin: accepted"}

    def thaw(self, key):
        self.archived.discard(key)


@pytest.fixture()
def cold_rig(tmp_path):
    state = StateDir(tmp_path / "state")
    twin = TwinStore()
    cold_twin = TwinColdStore()
    clock = {"now": T0}
    mgr = Manager(state=state, store=twin, cold_store=cold_twin,
                  now_fn=lambda: clock["now"])
    approvals.grant(state, "configure")
    mgr.configure(20, 10, 7, 2, 256)
    creds = tmp_path / "cold.creds"
    creds.write_text("COLD_ACCESS\nCOLD_SECRET\n")
    approvals.grant(state, "configure-cold")
    mgr.configure_cold("cold.example.invalid", "silo-cold",
                       restore_timeout_hours=12, restore_days=2,
                       creds_path=str(creds))
    return state, mgr, twin, cold_twin, clock


# -- ratification --------------------------------------------------------

def test_configure_cold_is_approval_gated(tmp_path):
    state = StateDir(tmp_path / "state")
    mgr = Manager(state=state, store=TwinStore())
    approvals.grant(state, "configure")
    mgr.configure(20, 10, 7, 2, 256)
    creds = tmp_path / "c"
    creds.write_text("A\nB\n")
    with pytest.raises(ApprovalRequired):
        mgr.configure_cold("e", "b", 12, 2, str(creds))


# -- mirror on put (one manifest, two homes) ------------------------------

def test_put_mirrors_to_cold_with_readback_rehash(cold_rig, tmp_path):
    state, mgr, twin, cold_twin, clock = cold_rig
    out = put_one(tmp_path, mgr)
    assert out["cold"] == {"mirrored": True, "chunks": 1}
    assert out["stored"] in cold_twin.objects
    assert cold_twin.objects[out["stored"]] == twin.objects[out["stored"]]
    events = [e["event"] for e in state.read_manifest()]
    assert events == ["put", "cold-put"]


def test_cold_failure_never_unwinds_the_primary_put(cold_rig, tmp_path):
    state, mgr, twin, cold_twin, clock = cold_rig
    cold_twin.dead = True
    out = put_one(tmp_path, mgr)
    assert out["cold"]["mirrored"] is False
    assert out["stored"] in twin.objects          # primary put stands
    events = [e["event"] for e in state.read_manifest()]
    assert events == ["put", "cold-put-failed"]


def test_cold_readback_mismatch_is_a_failed_mirror(cold_rig, tmp_path):
    state, mgr, twin, cold_twin, clock = cold_rig
    data = b'{"income": 1}\n'
    # corrupt whatever lands under this name in the cold home only
    class Corrupting(TwinColdStore):
        def get(self, key):
            return b"not what was sent"
    corrupting = Corrupting()
    mgr._injected_cold_store = corrupting
    out = put_one(tmp_path, mgr, data=data)
    assert out["cold"]["mirrored"] is False
    assert "mismatch" in out["cold"]["why"]


# -- the two-phase rehearsal ----------------------------------------------

def test_archived_object_pends_and_requests_restore(cold_rig, tmp_path):
    state, mgr, twin, cold_twin, clock = cold_rig
    out = put_one(tmp_path, mgr)
    cold_twin.archived.add(out["stored"])         # nightly transition
    rec = mgr.rehearse_cold()
    assert rec["outcome"] == "pending"            # NEITHER green nor red
    assert rec["pending"][0]["key"] == out["stored"]
    assert cold_twin.restore_requests == [(out["stored"], 2)]


def test_second_invocation_resolves_pending_to_green(cold_rig, tmp_path):
    state, mgr, twin, cold_twin, clock = cold_rig
    out = put_one(tmp_path, mgr)
    cold_twin.archived.add(out["stored"])
    mgr.rehearse_cold()                            # phase A
    cold_twin.thaw(out["stored"])                  # restore delivered
    clock["now"] = T0 + timedelta(hours=3)
    rec = mgr.rehearse_cold()                      # phase B
    assert rec["outcome"] == "green"
    assert rec["resolved"] == [out["stored"]]
    assert rec["pending"] == []


def test_stuck_restore_keeps_its_first_since_and_goes_overdue(
        cold_rig, tmp_path):
    state, mgr, twin, cold_twin, clock = cold_rig
    out = put_one(tmp_path, mgr)
    cold_twin.archived.add(out["stored"])
    mgr.rehearse_cold()
    clock["now"] = T0 + timedelta(hours=8)
    rec2 = mgr.rehearse_cold()                     # still pending
    # the clock did NOT reset: since is the FIRST request time
    assert rec2["pending"][0]["since"] == T0.isoformat()
    # only one restore request went to the wire
    assert len(cold_twin.restore_requests) == 1
    # 8h < 12h wall: pending, not yet a breach
    rep = mgr.report()
    assert not any("restore-overdue" in b for b in rep["breaches"])
    assert rep["cold"]["pending"][0]["age_hours"] == 8.0
    clock["now"] = T0 + timedelta(hours=13)
    rep = mgr.report()                             # 13h > 12h wall
    assert any("restore-overdue" in b for b in rep["breaches"])
    assert rep["escalate"] is True


def test_cold_corruption_is_red_not_pending(cold_rig, tmp_path):
    state, mgr, twin, cold_twin, clock = cold_rig
    out = put_one(tmp_path, mgr)
    cold_twin.corrupt[out["stored"]] = b"rot"
    rec = mgr.rehearse_cold()
    assert rec["outcome"] == "red"
    assert rec["mismatches"][0]["problem"] == "digest"


def test_never_mirrored_is_red_drift_not_absence(cold_rig, tmp_path):
    state, mgr, twin, cold_twin, clock = cold_rig
    cold_twin.dead = True
    out = put_one(tmp_path, mgr)                   # mirror fails
    cold_twin.dead = False
    rec = mgr.rehearse_cold()
    assert rec["outcome"] == "red"
    assert rec["never_mirrored"] == [out["stored"]]


def test_unreachable_cold_endpoint_is_its_own_honest_outcome(
        cold_rig, tmp_path):
    state, mgr, twin, cold_twin, clock = cold_rig
    put_one(tmp_path, mgr)
    cold_twin.dead = True
    rec = mgr.rehearse_cold()
    assert rec["outcome"] == "unreachable"


# -- report doctrine -------------------------------------------------------

def test_no_cold_rehearsal_ever_is_a_named_breach(cold_rig, tmp_path):
    state, mgr, twin, cold_twin, clock = cold_rig
    put_one(tmp_path, mgr)
    rep = mgr.report()
    assert any("no cold rehearsal has EVER" in b for b in rep["breaches"])


def test_green_cold_rehearsal_clears_the_board(cold_rig, tmp_path):
    state, mgr, twin, cold_twin, clock = cold_rig
    put_one(tmp_path, mgr)
    mgr.rehearse()
    rec = mgr.rehearse_cold()
    assert rec["outcome"] == "green"
    rep = mgr.report()
    assert rep["breaches"] == []
    assert rep["cold"]["last"]["outcome"] == "green"


def test_hot_rehearsal_untouched_by_cold_records(cold_rig, tmp_path):
    state, mgr, twin, cold_twin, clock = cold_rig
    out = put_one(tmp_path, mgr)
    cold_twin.archived.add(out["stored"])
    mgr.rehearse_cold()                            # a cold pending...
    rec = mgr.rehearse()                           # ...is invisible hot
    assert rec["outcome"] == "green"


# -- consented delete covers both homes -------------------------------------

def test_delete_removes_cold_copy_under_same_consent(cold_rig, tmp_path):
    state, mgr, twin, cold_twin, clock = cold_rig
    out = put_one(tmp_path, mgr)
    approvals.grant(state, "delete")
    res = mgr.delete(out["stored"])
    assert res["cold_deleted"] is True
    assert out["stored"] not in cold_twin.objects


# -- cold-backfill and rotation (cst-px98.2.1) ----------------------------

def _age(clock, days):
    clock["now"] = clock["now"] + timedelta(days=days)


def _put_unmirrored(tmp_path, mgr, cold_twin, name, data, set_name):
    """Simulate the pre-rev-2 cron: a put whose mirror never happened
    (the real gap: 8 dedi1-offsite objects, 2026-12-14/15)."""
    cold_twin.dead = True
    out = put_one(tmp_path, mgr, name, data, set_name=set_name)
    cold_twin.dead = False
    assert out["cold"]["mirrored"] is False
    return out["stored"]


def test_backfill_mirrors_never_mirrored_and_cold_rehearsal_goes_green(
        cold_rig, tmp_path):
    state, mgr, twin, cold_twin, clock = cold_rig
    k1 = _put_unmirrored(tmp_path, mgr, cold_twin, "a.tar", b"A" * 10,
                         "dedi1-offsite")
    k2 = put_one(tmp_path, mgr, "b.tar", b"B" * 10,
                 set_name="dedi1-offsite")["stored"]
    assert mgr.rehearse_cold()["never_mirrored"] == [k1]
    out = mgr.cold_backfill()
    assert out["mirrored"] == [k1] and out["already_mirrored"] == 1
    assert out["failed"] == []
    assert k1 in cold_twin.objects and k2 in cold_twin.objects
    rec = mgr.rehearse_cold()
    assert rec["outcome"] == "green" and rec["never_mirrored"] == []
    assert mgr.cold_backfill()["mirrored"] == []        # idempotent


def test_backfill_refuses_to_launder_a_corrupt_hot_copy(cold_rig, tmp_path):
    state, mgr, twin, cold_twin, clock = cold_rig
    k = _put_unmirrored(tmp_path, mgr, cold_twin, "a.tar", b"A" * 10,
                        "dedi1-offsite")
    twin.corrupt[k] = b"Z" * 10
    out = mgr.cold_backfill()
    assert out["mirrored"] == []
    assert out["failed"][0]["key"] == k
    assert out["failed"][0]["why"]["problem"] == "digest"
    assert k not in cold_twin.objects


def test_configure_rotation_is_gated_and_needs_cold(cold_rig, tmp_path):
    state, mgr, twin, cold_twin, clock = cold_rig
    with pytest.raises(ApprovalRequired):
        mgr.configure_rotation("dedi1-offsite", 30)
    approvals.grant(state, "configure-rotation")
    out = mgr.configure_rotation("dedi1-offsite", 30)
    assert out["rotation"] == {"dedi1-offsite": 30}
    # a rig with no cold target cannot ratify a rotation
    state2 = StateDir(tmp_path / "s2")
    mgr2 = Manager(state=state2, store=TwinStore())
    approvals.grant(state2, "configure")
    mgr2.configure(20, 10, 7, 2, 256)
    approvals.grant(state2, "configure-rotation")
    from scutl_silo.core import NotProvisioned
    with pytest.raises(NotProvisioned):
        mgr2.configure_rotation("x", 30)


def _ratify(state, mgr, days=30):
    approvals.grant(state, "configure-rotation")
    mgr.configure_rotation("dedi1-offsite", days)


def test_rotate_moves_old_proven_objects_and_views_follow(cold_rig, tmp_path):
    state, mgr, twin, cold_twin, clock = cold_rig
    _ratify(state, mgr)
    old = put_one(tmp_path, mgr, "old.tar", b"O" * 20,
                  set_name="dedi1-offsite")["stored"]
    other = put_one(tmp_path, mgr, "x.tar", b"X" * 5,
                    set_name="grade-night")["stored"]
    _age(clock, 20)
    new = put_one(tmp_path, mgr, "new.tar", b"N" * 7,
                  set_name="dedi1-offsite")["stored"]
    _age(clock, 11)                       # old=31d, new=11d, other=31d
    dry = mgr.rotate(dry_run=True)
    assert [r["key"] for r in dry["rotated"]] == [old]
    assert old in twin.objects            # dry run touched nothing
    out = mgr.rotate()
    assert [r["key"] for r in out["rotated"]] == [old]
    assert out["held"] == [] and out["candidates"] == 1
    assert old not in twin.objects and old in cold_twin.objects
    assert other in twin.objects and new in twin.objects   # unratified set, young object
    ev = [e for e in state.read_manifest() if e["event"] == "rotated"]
    assert len(ev) == 1 and ev[0]["key"] == old and ev[0]["cold_verified"]
    # hot views: not a loss, not drift; sizes count the hot bucket only
    inv = mgr.inventory()
    assert inv["missing_remote"] == [] and inv["cold_only"] == 1
    assert inv["objects"] == 3 and inv["expected_keys"] == 2
    hot = mgr.rehearse()
    assert hot["outcome"] == "green" and hot["objects"] == 2
    assert hot["cold_only_skipped"] == 1 and hot["bytes"] == 12
    # cold view still covers it; report stays unescalated
    cold = mgr.rehearse_cold()
    assert cold["outcome"] == "green" and cold["fetched"] == 3
    rep = mgr.report()
    assert rep["escalate"] is False
    assert rep["cold"]["cold_only_objects"] == 1
    assert rep["cold"]["rotation"] == {"dedi1-offsite": 30}
    # second rotate is a no-op
    assert mgr.rotate()["rotated"] == []


def test_rotate_holds_unproven_cold_copies(cold_rig, tmp_path):
    state, mgr, twin, cold_twin, clock = cold_rig
    _ratify(state, mgr)
    never = _put_unmirrored(tmp_path, mgr, cold_twin, "n.tar", b"N" * 9,
                            "dedi1-offsite")
    bad = put_one(tmp_path, mgr, "bad.tar", b"B" * 9,
                  set_name="dedi1-offsite")["stored"]
    gone = put_one(tmp_path, mgr, "gone.tar", b"G" * 9,
                   set_name="dedi1-offsite")["stored"]
    pend = put_one(tmp_path, mgr, "p.tar", b"P" * 9,
                   set_name="dedi1-offsite")["stored"]
    cold_twin.corrupt[bad] = b"Q" * 9
    del cold_twin.objects[gone]
    cold_twin.archived.add(pend)
    _age(clock, 31)
    out = mgr.rotate()
    assert out["rotated"] == [] and len(out["held"]) == 4
    whys = {h["key"]: h["why"] for h in out["held"]}
    assert "never-mirrored" in whys[never]
    assert "MISMATCH" in whys[bad]
    assert "MISSING" in whys[gone]
    assert "pending" in whys[pend]
    for k in (never, bad, gone, pend):
        assert k in twin.objects          # every hot copy kept
    assert not [e for e in state.read_manifest() if e["event"] == "rotated"]
    # unreachable cold: held, hot kept, nothing recorded
    cold_twin.dead = True
    out = mgr.rotate()
    assert out["rotated"] == [] and len(out["held"]) == 4
    whys = {h["key"]: h["why"] for h in out["held"]}
    assert "never-mirrored" in whys.pop(never)
    assert all("unreachable" in w for w in whys.values())
    assert all(k in twin.objects for k in (never, bad, gone, pend))


def test_rotated_get_reads_cold_and_pending_is_named(cold_rig, tmp_path):
    state, mgr, twin, cold_twin, clock = cold_rig
    _ratify(state, mgr)
    k = put_one(tmp_path, mgr, "old.tar", b"O" * 20,
                set_name="dedi1-offsite")["stored"]
    _age(clock, 31)
    assert mgr.rotate()["rotated"][0]["key"] == k
    out = mgr.get(k, str(tmp_path / "restore"))
    assert out["verified"] is True and out["tier"] == "cold"
    assert (tmp_path / "restore" / "old.tar").read_bytes() == b"O" * 20
    cold_twin.archived.add(k)
    from scutl_silo.core import ColdRestorePending
    with pytest.raises(ColdRestorePending):
        mgr.get(k, str(tmp_path / "restore2"))
    assert cold_twin.restore_requests == [(k, 2)]
    assert not (tmp_path / "restore2" / "old.tar").exists()


def test_delete_of_rotated_object_removes_cold_copy_only(cold_rig, tmp_path):
    state, mgr, twin, cold_twin, clock = cold_rig
    _ratify(state, mgr)
    k = put_one(tmp_path, mgr, "old.tar", b"O" * 20,
                set_name="dedi1-offsite")["stored"]
    _age(clock, 31)
    mgr.rotate()
    approvals.grant(state, "delete")
    out = mgr.delete(k)
    assert out["cold_deleted"] is True
    assert k not in cold_twin.objects
    assert k not in mgr._inventory()
    assert mgr.rehearse_cold()["objects"] == 0


# -- windowed rehearsal (cst-y0a6): bounded egress, nothing hidden ----------

def _ages(rig_clock, days):
    rig_clock["now"] = rig_clock["now"] + timedelta(days=days)


def test_windowed_first_run_proves_everything_and_lists_it(cold_rig, tmp_path):
    state, mgr, twin, cold_twin, clock = cold_rig
    keys = [put_one(tmp_path, mgr, f"f{i}.jsonl", b"x" * (i + 1))["stored"]
            for i in range(3)]
    # the put-time read-back is the first proof: nothing is due yet
    assert mgr.rehearse_cold(windowed=True)["fetched"] == 0
    _ages(clock, 8)                        # interval 7 -> all due
    rec = mgr.rehearse_cold(windowed=True)
    assert rec["outcome"] == "green"
    assert rec["checked"] == 3 and rec["fetched"] == 3
    assert sorted(rec["proven"]) == sorted(keys)
    assert rec["scope"]["due"] == 3 and rec["scope"]["deferred"] == 0


def test_windowed_second_run_inside_interval_fetches_nothing(cold_rig, tmp_path):
    state, mgr, twin, cold_twin, clock = cold_rig
    put_one(tmp_path, mgr)
    mgr.rehearse_cold(windowed=True)
    _ages(clock, 1)
    rec = mgr.rehearse_cold(windowed=True)
    assert rec["outcome"] == "green" and rec["fetched"] == 0
    assert rec["scope"]["unselected_proven"] == 1
    assert mgr.report()["breaches"] == []


def test_windowed_budget_takes_oldest_first_and_names_the_deferred(
        cold_rig, tmp_path):
    state, mgr, twin, cold_twin, clock = cold_rig
    a = put_one(tmp_path, mgr, "a.jsonl", b"a" * 100)
    _ages(clock, 1)
    b = put_one(tmp_path, mgr, "b.jsonl", b"b" * 100)
    # prove a, then (a day later) b, so a's proof is the older one
    mgr.rehearse_cold(windowed=True)       # proves both; a and b same ts
    _ages(clock, 8)                        # interval is 7 -> both due
    # budget fits one object only
    rec = mgr.rehearse_cold(windowed=True, budget_mb=0)
    assert rec["checked"] == 1 and rec["scope"]["deferred"] == 1
    first = rec["proven"][0]
    _ages(clock, 1)
    rec2 = mgr.rehearse_cold(windowed=True, budget_mb=0)
    assert rec2["checked"] == 1 and rec2["proven"][0] != first
    assert {first, rec2["proven"][0]} == {a["stored"], b["stored"]}


def test_windowed_green_run_cannot_hide_a_proof_past_the_horizon(
        cold_rig, tmp_path):
    state, mgr, twin, cold_twin, clock = cold_rig
    put_one(tmp_path, mgr, "a.jsonl", b"a" * 100)
    put_one(tmp_path, mgr, "b.jsonl", b"b" * 100)
    mgr.rehearse_cold(windowed=True)
    _ages(clock, 15)                       # horizon 7*2=14 -> both stale
    rec = mgr.rehearse_cold(windowed=True, budget_mb=0)   # proves one
    assert rec["outcome"] == "green"
    rep = mgr.report()
    assert any("cold proof stale: 1 object" in b for b in rep["breaches"])
    assert rep["cold"]["proof"]["stale"]


def test_legacy_full_green_record_counts_as_proof(cold_rig, tmp_path):
    state, mgr, twin, cold_twin, clock = cold_rig
    put_one(tmp_path, mgr)
    rec = mgr.rehearse_cold()              # pre-window full record...
    assert "proven" in rec
    # ...and an even older record written before 'proven' existed
    legacy = {k: v for k, v in rec.items() if k not in ("proven", "checked")}
    state.append_rehearsal(legacy)
    _ages(clock, 1)
    rec2 = mgr.rehearse_cold(windowed=True)
    assert rec2["fetched"] == 0 and rec2["scope"]["unselected_proven"] == 1
    assert mgr.report()["breaches"] == []


def test_windowed_still_names_never_mirrored_outside_the_window(
        cold_rig, tmp_path):
    state, mgr, twin, cold_twin, clock = cold_rig
    put_one(tmp_path, mgr, "a.jsonl")
    cold_twin.dead = True                  # b's mirror fails at put time
    try:
        put_one(tmp_path, mgr, "b.jsonl")
    finally:
        cold_twin.dead = False
    rec = mgr.rehearse_cold(windowed=True)
    assert rec["outcome"] == "red" and rec["never_mirrored"]
    assert rec["fetched"] == 0             # a inside interval, b has no mirror


def test_windowed_pending_is_always_selected_until_resolved(cold_rig, tmp_path):
    state, mgr, twin, cold_twin, clock = cold_rig
    out = put_one(tmp_path, mgr)
    cold_twin.archived.add(out["stored"])
    _ages(clock, 8)                        # due; the archive pends it
    rec = mgr.rehearse_cold(windowed=True)
    assert rec["outcome"] == "pending"
    _ages(clock, 1)
    cold_twin.thaw(out["stored"])
    rec2 = mgr.rehearse_cold(windowed=True)
    assert rec2["outcome"] == "green" and rec2["resolved"] == [out["stored"]]
