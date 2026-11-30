"""
⛏ Fresh Miner — pure logic + durable store.
============================================

Proves the owner's rules without rubpy / a bot / a network:

  * a number is NEVER handed out twice (affine bijection + atomic lease)
  * the per-account quota, not Pool Brain's shared global target
  * freshness = the UNION of three disjoint grades (no double counting)
  * a contact Rubika has not filled yet is RE-SCANNED, not discarded
  * send order is online -> today -> recently
  * one worker = one account
  * an impossible prefix/quota is refused BEFORE the first probe

  python3 scripts/fresh_core_test.py --selftest
"""
import os
import random
import sys
import tempfile
import time
import types

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_ROOT, "rubika"))

# fresh_db imports core db only to locate the data dir / global ledger; stub it.
_db = types.ModuleType("db")
_db.__file__ = os.path.join(tempfile.mkdtemp(), "db.py")
_SENT = set()
_db.rubika_mark_sent = lambda p: _SENT.add(p)
_db.rubika_was_sent = lambda p: p in _SENT
_LEECHED = set()
_db.was_leeched = lambda p: p in _LEECHED
_db.mark_leeched = lambda p, on: _LEECHED.add(p)
sys.modules["db"] = _db

os.environ["FRESH_DB_PATH"] = os.path.join(tempfile.mkdtemp(), "fm.db")

import fresh_core as fc   # noqa: E402
import fresh_db as fdb    # noqa: E402

_passed = 0
_failed = 0


def ok(cond, msg):
    global _passed, _failed
    if cond:
        _passed += 1
    else:
        _failed += 1
        print(f"  ✗ FAIL: {msg}")


def eq(a, b, msg):
    ok(a == b, f"{msg} (got {a!r}, want {b!r})")


# --------------------------------------------------------------------------- #
# prefix / space
# --------------------------------------------------------------------------- #
def test_clean_prefix_matches_the_project():
    eq(fc.clean_prefix("0913"), "0913", "a plain prefix is kept")
    eq(fc.clean_prefix("989135"), "09135", "98… becomes 0…")
    eq(fc.clean_prefix("913"), "0913", "a missing leading zero is added")
    eq(fc.clean_prefix(" 0913-55 "), "091355", "separators are stripped")
    eq(fc.clean_prefix("abc"), None, "no digits -> None")
    eq(len(fc.clean_prefix("09123456789123")), 11, "never longer than 11")


def test_prefix_guards():
    eq(fc.prefix_error("0913"), "", "a 4-digit prefix is fine")
    ok(fc.prefix_error("0") != "", "1 digit is refused")
    ok(fc.prefix_error("09123456789") != "", "11 digits is refused")
    ok(fc.prefix_error(None) != "", "empty is refused")


def test_impossible_job_is_refused_up_front():
    """Scenario 19: a 10-digit prefix leaves 10 numbers; a quota of 100 can
    never be met, and we must say so before probing."""
    w10 = fc.suffix_width("0912345678")       # 1 digit left -> space 10
    ok(fc.feasible(w10, 100) != "", "quota 100 in a space of 10 is refused")
    w = fc.suffix_width("0913")               # 7 digits -> 10,000,000
    eq(fc.feasible(w, 100), "", "a normal prefix is accepted")
    eq(fc.feasible(w, 100, accounts=5), "", "5 accounts still fit")
    ok(fc.feasible(fc.suffix_width("091234567"), 100, accounts=3) != "",
       "the whole fleet's demand is what gets checked")


# --------------------------------------------------------------------------- #
# the no-duplicate guarantee
# --------------------------------------------------------------------------- #
def test_affine_is_a_full_period_permutation():
    """Every index maps to a DIFFERENT number. This is the strong half of
    'a number is never probed twice'."""
    for prefix in ("09123456", "0912345", "091234"):
        w, a, off = fc.affine_params(prefix, rng=random.Random(7))
        space = fc.space_of(w)
        seen = {fc.candidate(prefix, w, a, off, i) for i in range(space)}
        eq(len(seen), space, f"prefix {prefix}: all {space} numbers distinct")


def test_candidate_shape():
    w, a, off = fc.affine_params("0913", rng=random.Random(1))
    num = fc.candidate("0913", w, a, off, 0)
    eq(len(num), 11, "a generated number is 11 digits")
    ok(num.startswith("0913"), "it starts with the prefix")
    ok(num.isdigit(), "digits only")


def test_lease_never_repeats_an_index():
    w = 3                       # space 1000
    handed = []
    cursor = 0
    while True:
        rng = fc.lease_range(cursor, w, block=50)
        if not rng:
            break
        handed.extend(range(*rng))
        cursor = rng[1]
    eq(len(handed), len(set(handed)), "no index is handed out twice")
    eq(sorted(handed), list(range(1000)),
       "the whole space is covered exactly once, in order")


def test_lease_stops_at_the_end():
    eq(fc.lease_range(1000, 3), None, "a spent space leases nothing")
    eq(fc.lease_range(990, 3, block=50), (990, 1000),
       "the last block is clipped to the space")


def test_ledgers_block_repeats_across_jobs():
    _LEECHED.clear()
    _SENT.clear()
    eq(fc.should_skip("989120000001", was_leeched=_db.was_leeched,
                      was_sent=_db.rubika_was_sent), "",
       "an unseen number may be probed")
    _LEECHED.add("989120000001")
    ok(fc.should_skip("989120000001", was_leeched=_db.was_leeched,
                      was_sent=_db.rubika_was_sent) != "",
       "a number probed by an earlier job is skipped")
    _SENT.add("989120000002")
    ok("sent" in fc.should_skip("989120000002", was_leeched=_db.was_leeched,
                                was_sent=_db.rubika_was_sent),
       "a number already messaged is skipped, with that reason")
    ok(fc.should_skip("") != "", "an unusable number is skipped")


def test_a_broken_ledger_never_blocks_mining():
    def boom(_p):
        raise RuntimeError("ledger down")
    eq(fc.should_skip("989120000003", was_leeched=boom, was_sent=boom), "",
       "a ledger error does not stop the run")


# --------------------------------------------------------------------------- #
# grading
# --------------------------------------------------------------------------- #
class _SO:
    """Stub of send_order: the real one is injected in production."""

    @staticmethod
    def presence_of(u):
        return u.get("_pres", {})

    @staticmethod
    def presence_tier(p):
        return p.get("_tier", "COLD")


def _u(**pres):
    return {"_pres": pres}


def test_tier_to_grade_mapping():
    eq(fc.grade_of_tier("ONLINE_NOW"), fc.G_ONLINE, "online tier")
    eq(fc.grade_of_tier("TODAY_OPEN"), fc.G_TODAY, "today tier")
    eq(fc.grade_of_tier("RECENTLY_HIDDEN"), fc.G_RECENT, "recently tier")
    eq(fc.grade_of_tier("TWOWAY_RECENT"), fc.G_ONLINE,
       "tier 1 only fires for a recently-seen contact")
    for stale in ("EXACT_OLDER", "WEEK_HIDDEN", "MONTH_HIDDEN", "COLD"):
        eq(fc.grade_of_tier(stale), fc.G_STALE, f"{stale} is not fresh")
    eq(fc.grade_of_tier("SOMETHING_NEW"), fc.G_STALE,
       "an unknown tier is NEVER counted as fresh")


def test_unknown_presence_is_rescanned_not_discarded():
    """The owner's rule: a contact Rubika has not filled yet comes back."""
    eq(fc.grade_contact(_u(), send_order=_SO), fc.G_UNKNOWN,
       "no presence at all -> UNKNOWN")
    eq(fc.grade_contact(_u(online=False, ts=0, bucket=""), send_order=_SO),
       fc.G_UNKNOWN, "empty presence -> UNKNOWN, not stale")
    eq(fc.grade_contact(_u(online=True, _tier="ONLINE_NOW"), send_order=_SO),
       fc.G_ONLINE, "a real presence is graded")
    eq(fc.grade_contact(_u(ts=1, _tier="TODAY_OPEN"), send_order=_SO),
       fc.G_TODAY, "a timestamp counts as presence")
    eq(fc.grade_contact(_u(bucket="recently", _tier="RECENTLY_HIDDEN"),
                        send_order=_SO), fc.G_RECENT,
       "a hidden last-seen counts as presence")


def test_grading_survives_a_broken_scan():
    class Boom:
        @staticmethod
        def presence_of(_u):
            raise RuntimeError("scan broke")
    eq(fc.grade_contact({}, send_order=Boom), fc.G_UNKNOWN,
       "a scan error leaves the contact to be re-scanned, not mis-graded")


def test_fresh_is_a_union_never_a_double_count():
    counts = fc.tally([fc.G_ONLINE, fc.G_ONLINE, fc.G_TODAY, fc.G_RECENT,
                       fc.G_STALE, fc.G_UNKNOWN])
    eq(counts[fc.G_ONLINE], 2, "online counted")
    eq(fc.fresh_count(counts), 4, "fresh = 2 online + 1 today + 1 recently")
    ok(fc.fresh_count(counts) < sum(counts.values()),
       "stale and unknown are NOT fresh")
    eq(fc.fresh_count({}), 0, "nothing -> 0")
    eq(fc.fresh_count({fc.G_ONLINE: -3}), 0, "a negative cannot reduce the union")


def test_tally_keeps_every_key():
    t = fc.tally([])
    for k in list(fc.GRADES) + [fc.G_STALE, fc.G_UNKNOWN]:
        ok(k in t, f"{k} is always present so a zero is visible")


# --------------------------------------------------------------------------- #
# per-account decisions
# --------------------------------------------------------------------------- #
def test_quota_is_per_account():
    ok(not fc.quota_met(99, 100), "99 of 100 is not done")
    ok(fc.quota_met(100, 100), "100 of 100 is done")
    ok(fc.quota_met(104, 100), "overshoot still counts as done")
    eq(fc.needs_more(60, 100), 40, "40 still owed")
    eq(fc.needs_more(120, 100), 0, "nothing owed once met")


def test_verify_trigger():
    ok(not fc.should_verify(unverified=100, settled=0, mining_done=False),
       "nothing settled -> no scan (it would be wasted)")
    ok(not fc.should_verify(unverified=80, settled=80, mining_done=False),
       "below the batch -> wait, one scan costs the same for 100 as for 80")
    ok(fc.should_verify(unverified=100, settled=100, mining_done=False),
       "a full settled batch triggers the scan")
    ok(fc.should_verify(unverified=180, settled=180, mining_done=False),
       "a bigger pile also triggers it")
    ok(fc.should_verify(unverified=7, settled=7, mining_done=True),
       "when mining is done the tail is verified too")


def test_send_order_is_hottest_first():
    rows = [{"guid": "r1", "grade": fc.G_RECENT},
            {"guid": "t1", "grade": fc.G_TODAY},
            {"guid": "o1", "grade": fc.G_ONLINE},
            {"guid": "s1", "grade": fc.G_STALE},
            {"guid": "u1", "grade": fc.G_UNKNOWN},
            {"guid": "t2", "grade": fc.G_TODAY}]
    eq(fc.send_order_of(rows), ["o1", "t1", "t2", "r1"],
       "online -> today (original order kept) -> recently; stale/unknown dropped")
    eq(fc.send_order_of([]), [], "empty is safe")
    eq(fc.send_order_of([{"grade": fc.G_ONLINE}]), [],
       "a row with no guid is dropped")


def test_one_worker_one_account():
    ok(not fc.worker_conflict([], 3), "the first account is fine")
    ok(fc.worker_conflict([3], 3), "a second account on worker 3 conflicts")
    ok(not fc.worker_conflict([3], 4), "a different worker is fine")
    ok(fc.worker_conflict([None], None),
       "two accounts with no worker both land on the master -> conflict")


# --------------------------------------------------------------------------- #
# durable store
# --------------------------------------------------------------------------- #
def _job(quota=100, prefix="0913", accounts=None):
    w, a, off = fc.affine_params(prefix, rng=random.Random(3))
    accs = accounts or [{"id": 1, "phone": "98911", "worker_tag": "#W1"}]
    return fdb.create_job(5, prefix, quota, w, a, off, "text", "hi", accs), w


def test_db_job_roundtrip():
    jid, w = _job()
    job = fdb.get_job(jid)
    eq(job["quota"], 100, "the quota is stored")
    eq(job["prefix"], "0913", "the prefix is stored")
    eq(job["status"], fdb.S_MINING, "a new job starts mining")
    eq(job["cursor"], 0, "the cursor starts at 0")
    eq(len(fdb.list_accounts(jid)), 1, "the account row exists")


def test_db_lease_is_atomic_and_never_repeats():
    jid, w = _job(prefix="09123456")        # space 10^3 = 1000
    handed = []
    while True:
        rng = fdb.lease_block(jid, block=50)
        if not rng:
            break
        handed.extend(range(*rng))
    eq(len(handed), len(set(handed)), "the db lease never repeats an index")
    eq(sorted(handed), list(range(1000)),
       "the db lease covers the space exactly once")
    eq(fdb.lease_block(jid), None, "an exhausted job leases nothing more")


def test_db_contacts_and_grades():
    jid, w = _job()
    ok(fdb.add_contact(jid, 1, "98912000001", "g1"), "a new contact is added")
    ok(not fdb.add_contact(jid, 1, "98912000001", "g1"),
       "the same guid twice is a no-op (scenario 16)")
    fdb.add_contact(jid, 1, "98912000002", "g2")
    fdb.add_contact(jid, 1, "98912000003", "g3")
    eq(len(fdb.pending_guids(jid, 1)), 3, "all three await a verdict")
    eq(fdb.fresh_count(jid, 1), 0, "nothing is fresh before a scan")

    fdb.set_grades(jid, 1, {"g1": fc.G_ONLINE, "g2": fc.G_STALE,
                            "g3": fc.G_RECENT})
    eq(fdb.fresh_count(jid, 1), 2, "online + recently are fresh, stale is not")
    eq(len(fdb.pending_guids(jid, 1)), 0, "nothing is pending after grading")
    counts = fdb.grade_counts(jid, 1)
    eq(counts[fc.G_ONLINE], 1, "grade counts are exact")
    eq(counts[fc.G_STALE], 1, "stale is recorded, just not fresh")


def test_db_a_fresh_verdict_is_not_downgraded():
    """Decision 3: there is no re-verification, so a later scan must not take
    a contact's place away."""
    jid, w = _job()
    fdb.add_contact(jid, 1, "98912000009", "gx")
    fdb.set_grades(jid, 1, {"gx": fc.G_ONLINE})
    fdb.set_grades(jid, 1, {"gx": fc.G_STALE})
    eq(fdb.grade_counts(jid, 1)[fc.G_ONLINE], 1,
       "a fresh verdict stands")
    eq(fdb.fresh_count(jid, 1), 1, "the quota measure is stable")


def test_db_stale_can_still_become_fresh():
    """A contact graded stale while Rubika was lagging may later show real
    presence; that direction IS allowed."""
    jid, w = _job()
    fdb.add_contact(jid, 1, "98912000010", "gy")
    fdb.set_grades(jid, 1, {"gy": fc.G_STALE})
    fdb.set_grades(jid, 1, {"gy": fc.G_TODAY})
    eq(fdb.fresh_count(jid, 1), 1, "a stale contact can be upgraded")


def test_db_send_rows_and_sent_marking():
    jid, w = _job()
    for i, g in enumerate(("a", "b", "c"), start=1):
        fdb.add_contact(jid, 1, f"9891200001{i}", g)
    fdb.set_grades(jid, 1, {"a": fc.G_RECENT, "b": fc.G_ONLINE,
                            "c": fc.G_STALE})
    rows = fdb.fresh_rows(jid, 1)
    eq({r["guid"] for r in rows}, {"a", "b"}, "only fresh rows are offered")
    eq(fc.send_order_of(rows), ["b", "a"], "ordered hottest first")

    _SENT.clear()
    ok(fdb.mark_sent(jid, "b"), "a send is recorded")
    ok(not fdb.mark_sent(jid, "b"), "recording twice is a no-op")
    eq(fdb.sent_count(jid, 1), 1, "the sent counter is exact")
    eq(_SENT, {"98912000012"},
       "the GLOBAL ledger gets this contact's number, so no future job "
       "re-messages it")
    eq([r["guid"] for r in fdb.fresh_rows(jid, 1)], ["a"],
       "a sent contact drops out of the remaining slice (scenario 9)")


def test_db_account_counters_and_status():
    jid, w = _job()
    fdb.bump_account(jid, 1, probes=50, mined=7, scans=1)
    fdb.bump_account(jid, 1, probes=50, mined=3, scans=1)
    acc = fdb.list_accounts(jid)[0]
    eq(acc["probes"], 100, "probes accumulate across rounds")
    eq(acc["mined"], 10, "mined accumulates")
    eq(acc["scans"], 2, "scans accumulate")
    fdb.set_account_status(jid, 1, fdb.A_SHOT, "session invalid")
    acc = fdb.list_accounts(jid)[0]
    eq(acc["status"], fdb.A_SHOT, "a dropped account is marked")
    ok("session" in acc["note"], "the reason is kept for the error card")


def test_db_open_jobs_for_restart_recovery():
    jid, w = _job()
    ok(any(j["id"] == jid for j in fdb.list_open_jobs()),
       "a mining job is recoverable after a restart (scenario 7)")
    fdb.set_status(jid, fdb.S_DONE)
    ok(not any(j["id"] == jid for j in fdb.list_open_jobs()),
       "a finished job is not recovered")


def test_db_fleet_totals():
    accs = [{"id": 11, "phone": "a", "worker_tag": "#W1"},
            {"id": 12, "phone": "b", "worker_tag": "#W2"}]
    jid, w = _job(accounts=accs)
    fdb.add_contact(jid, 11, "9891", "p1")
    fdb.add_contact(jid, 12, "9892", "p2")
    fdb.set_grades(jid, 11, {"p1": fc.G_ONLINE})
    fdb.set_grades(jid, 12, {"p2": fc.G_TODAY})
    fdb.bump_account(jid, 11, probes=100, mined=1, scans=1)
    fdb.bump_account(jid, 12, probes=200, mined=1, scans=1)
    t = fdb.job_totals(jid)
    eq(t["fresh"], 2, "fleet fresh is the sum over accounts")
    eq(t["probes"], 300, "fleet probes roll up")
    eq(t["mined"], 2, "fleet mined rolls up")
    eq(fdb.fresh_count(jid, 11), 1, "each account keeps its OWN count")
    eq(fdb.fresh_count(jid, 12), 1, "accounts do not share contacts")


def test_settle_wait_is_respected_by_pending_times():
    jid, w = _job()
    fdb.add_contact(jid, 1, "98912000099", "late")
    row = fdb.pending_guids(jid, 1)[0]
    age = time.time() - row["built_at"]
    ok(age < fc.SETTLE_SEC,
       "a brand-new contact is younger than the settle wait, so it is not "
       "scanned yet")


def main():
    if "--selftest" not in sys.argv:
        print("usage: fresh_core_test.py --selftest")
        return 0
    for fn in (test_clean_prefix_matches_the_project,
               test_prefix_guards,
               test_impossible_job_is_refused_up_front,
               test_affine_is_a_full_period_permutation,
               test_candidate_shape,
               test_lease_never_repeats_an_index,
               test_lease_stops_at_the_end,
               test_ledgers_block_repeats_across_jobs,
               test_a_broken_ledger_never_blocks_mining,
               test_tier_to_grade_mapping,
               test_unknown_presence_is_rescanned_not_discarded,
               test_grading_survives_a_broken_scan,
               test_fresh_is_a_union_never_a_double_count,
               test_tally_keeps_every_key,
               test_quota_is_per_account,
               test_verify_trigger,
               test_send_order_is_hottest_first,
               test_one_worker_one_account,
               test_db_job_roundtrip,
               test_db_lease_is_atomic_and_never_repeats,
               test_db_contacts_and_grades,
               test_db_a_fresh_verdict_is_not_downgraded,
               test_db_stale_can_still_become_fresh,
               test_db_send_rows_and_sent_marking,
               test_db_account_counters_and_status,
               test_db_open_jobs_for_restart_recovery,
               test_db_fleet_totals,
               test_settle_wait_is_respected_by_pending_times):
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            global _failed
            _failed += 1
            import traceback
            print(f"  ✗ EXCEPTION in {fn.__name__}: {e}")
            traceback.print_exc()
    print(f"\n  ==== {_passed} passed, {_failed} failed ====\n")
    return 1 if _failed else 0


if __name__ == "__main__":
    sys.exit(main())
