"""
⚙ Live send card — two progress bars, honest buckets.
======================================================

Rebuilds the EXACT situation the owner reported on 2026-11-29:

    Contacts 838 · Sendable 691 · Chat Contacts 44
    ...and after 101 attempts the card claimed:
        Stage   : 🔹 TWO-WAY  (contacts with chat)
        One-way : 0 sent · 0 fail · done
        Two-way : 100 sent · 1 fail

44 two-way contacts cannot absorb 101 attempts. The card was handed
total_oneway=0 / total_twoway=691, so every one-way send was tallied as
two-way and the Stage line could never move off TWO-WAY.

  python3 scripts/send_card_test.py --selftest
"""
import os
import sys
import types

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_ROOT, "rubika"))

# send_integrate pulls in send_rotate -> worker / worker_transfer /
# rubika_client. None of them is installed in dev, and none is exercised here
# (this file only tests the CARD), so stub them the same way the other labs do.
_db = types.ModuleType("db")
_db.get_setting = lambda k, d=None: d
_db.set_setting = lambda k, v: None
_db.get_int_setting = lambda k, d: int(d)
_db.get_account = lambda aid: None
sys.modules["db"] = _db

_wk = types.ModuleType("worker")
_wk.worker_for_account = lambda acc: None
_wk.is_local = lambda w: True
sys.modules["worker"] = _wk

_wt = types.ModuleType("worker_transfer")
_wt.get_tried = lambda aid: []
_wt.add_tried = lambda aid, wid: None
_wt.set_tried = lambda aid, ids: None
_wt.clear_tried = lambda aid: None
sys.modules["worker_transfer"] = _wt

_rc = types.ModuleType("rubika_client")
_rc.normalize_phone = lambda p: str(p)
sys.modules["rubika_client"] = _rc

_ac = types.ModuleType("account_conn")
_ac.is_auth_error = lambda e: False
sys.modules["account_conn"] = _ac

import send_phase as sp        # noqa: E402
import send_live as sl        # noqa: E402
import send_integrate as si   # noqa: E402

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


# the owner's real numbers
TWOWAY_N = 44
TOTAL = 691
ONEWAY_N = TOTAL - TWOWAY_N

# recipients in REAL send order: the two-way block first, then one-way
TWO_GUIDS = [f"two{i}" for i in range(TWOWAY_N)]
ONE_GUIDS = [f"one{i}" for i in range(ONEWAY_N)]
RECIPIENTS = TWO_GUIDS + ONE_GUIDS


def _state():
    st = sp.PhaseState([0] * ONEWAY_N, [0] * TWOWAY_N, max_switches=3,
                       linear=True)
    st.set_split(set(TWO_GUIDS))
    return st


def _render(st, **kw):
    args = dict(phone="989389226350", tag="", worker_tag="#W9_125",
                worker_ip="45.38.60.138", state=st, elapsed=164,
                clock="2026-11-29 17:16:27")
    args.update(kw)
    return sl.render_live(**args)


# --------------------------------------------------------------------------- #
def test_the_reported_card_is_now_honest():
    """101 attempts: the first 44 are two-way, the remaining 57 are one-way."""
    st = _state()
    for i, g in enumerate(RECIPIENTS[:101]):
        if i == 44:                      # the one failure the owner saw
            st.record_fail("#W9_125", guid=g)
        else:
            st.record_ok("#W9_125", guid=g)

    two = st.stats[sp.PHASE_TWOWAY]
    one = st.stats[sp.PHASE_ONEWAY]
    eq(two["sent"] + two["fail"], 44,
       "the two-way bucket holds EXACTLY the 44 two-way contacts")
    eq(one["sent"] + one["fail"], 57, "the other 57 attempts are one-way")
    eq(st.total_sent() + st.total_fail(), 101, "nothing is lost")
    ok(two["sent"] + two["fail"] <= TWOWAY_N,
       "the two-way bucket can never exceed the number of two-way contacts")


def test_stage_moves_to_one_way():
    st = _state()
    eq(st.phase, sp.PHASE_TWOWAY, "a run starts in the TWO-WAY block")
    for g in RECIPIENTS[:TWOWAY_N]:
        st.record_ok("w", guid=g)
    eq(st.phase, sp.PHASE_ONEWAY,
       "once the 44 two-way contacts are done the Stage moves to ONE-WAY")
    ok("ONE-WAY" in sl.phase_label(st.phase), "the label follows")


def test_card_shows_two_bars_with_counts():
    st = _state()
    for g in RECIPIENTS[:101]:
        st.record_ok("#W9_125", guid=g)
    body = _render(st)
    ok("Two-way" in body and "One-way" in body, "both blocks are on the card")
    ok("44/44" in body, f"two-way bar shows 44/44\n{body}")
    ok("57/647" in body, f"one-way bar shows 57/647\n{body}")
    # two separate bars + the total line
    eq(body.count("["), 3, "three bars: two-way, one-way, total")
    ok("101/691" in body, "the total line still shows the whole run")


def test_bar_fills_per_block_not_globally():
    """The two-way bar must be FULL at 44/44 even though that is only 6% of
    the whole run — the old single bar made a finished block look idle."""
    st = _state()
    for g in TWO_GUIDS:
        st.record_ok("w", guid=g)
    body = _render(st)
    ok("[██████████] 44/44" in body, f"two-way bar is full\n{body}")
    ok("[░░░░░░░░░░] 0/647" in body, "one-way bar is still empty")


def test_guid_split_survives_a_cursor_reset():
    """A resume restarts the cursor; bucketing by guid must stay correct."""
    st = _state()
    for g in RECIPIENTS[:50]:
        st.record_ok("w", guid=g)
    st.cursor = 0                        # what a resume does
    st.record_ok("w", guid="two43")      # a two-way contact, cursor says 0
    eq(st.stats[sp.PHASE_TWOWAY]["sent"], 45,
       "a two-way guid is tallied as two-way even with the cursor reset")
    st.record_ok("w", guid="one500")
    eq(st.stats[sp.PHASE_ONEWAY]["sent"], 7,
       "a one-way guid is tallied as one-way even with the cursor reset")


def test_remote_totals_split_at_the_boundary():
    """A worker reports only cumulative ok/fail. Those totals must be split at
    the known boundary instead of all landing in one bucket."""
    si._live.clear()
    si.live_begin(7, "989389226350", total_oneway=ONEWAY_N,
                  total_twoway=TWOWAY_N, worker_tag="#W9_125",
                  worker_ip="45.38.60.138")
    si.live_sync_remote(7, worker_tag="#W9_125", total_ok=100, total_fail=1)
    st = si.live_state(7)
    two = st.stats[sp.PHASE_TWOWAY]
    one = st.stats[sp.PHASE_ONEWAY]
    eq(two["sent"] + two["fail"], 44, "remote: two-way bucket capped at 44")
    eq(one["sent"] + one["fail"], 57, "remote: the rest is one-way")
    eq(st.total_sent() + st.total_fail(), 101, "remote: nothing is lost")
    eq(st.phase, sp.PHASE_ONEWAY, "remote: Stage followed the cursor")
    si._live.clear()


def test_old_worker_without_twoway_count():
    """An un-updated worker omits `twoway`. The card must degrade to a single
    block rather than mislabel the run."""
    si._live.clear()
    si.live_begin(8, "9", total_oneway=0, total_twoway=TOTAL,
                  worker_tag="#W1", worker_ip="")
    si.live_sync_remote(8, worker_tag="#W1", total_ok=100, total_fail=1)
    st = si.live_state(8)
    eq(st.stats[sp.PHASE_TWOWAY]["sent"], 100,
       "degrades to one block, nothing lost")
    eq(st.total_fail(), 1, "the failure is kept")
    si._live.clear()


# --------------------------------------------------------------------------- #
# the server-switch complaint: "when the server changes the card stops being
# edited". live_finish() pops the entry at the end of a run, so a still-open
# card means the previous leg did not finish -> it is a continuation.
# --------------------------------------------------------------------------- #
def test_switch_keeps_the_same_card():
    si._live.clear()
    si.live_begin(9, "989389226350", total_oneway=ONEWAY_N,
                  total_twoway=TWOWAY_N, worker_tag="#W9_125",
                  worker_ip="45.38.60.138", twoway_guids=set(TWO_GUIDS))
    si._live[9]["msg_id"] = 55555        # the card has been posted
    st = si.live_state(9)
    for g in RECIPIENTS[:60]:
        st.record_ok("#W9_125", guid=g)

    si.live_note_switch(9, "#W3_200", "1.2.3.4")
    eq(si.live_state(9).switches, 1, "the switch is counted")

    # the resumed leg calls live_begin again
    si.live_begin(9, "989389226350", total_oneway=ONEWAY_N,
                  total_twoway=TWOWAY_N, worker_tag="#W3_200",
                  worker_ip="1.2.3.4", twoway_guids=set(TWO_GUIDS))
    eq(si._live[9]["msg_id"], 55555,
       "the SAME message is edited after a switch (no second card)")
    st2 = si.live_state(9)
    eq(st2.total_sent(), 60, "the counters survive the switch")
    eq(st2.switches, 1, "the switch count survives")
    eq(st2.stats[sp.PHASE_TWOWAY]["sent"], 44, "the two-way tally survives")
    eq(st2.stats[sp.PHASE_ONEWAY]["sent"], 16, "the one-way tally survives")
    eq(si._live[9]["worker_tag"], "#W3_200", "the worker line is repointed")
    body = _render(st2, worker_tag="#W3_200", worker_ip="1.2.3.4")
    ok("1/3 switches" in body, f"the card shows the switch\n{body}")
    si._live.clear()


def test_a_fresh_run_still_gets_a_new_card():
    si._live.clear()
    si.live_begin(10, "9", total_oneway=5, total_twoway=5, worker_tag="w",
                  worker_ip="")
    ok(si._live[10]["msg_id"] is None, "a fresh run starts with no message id")
    si.live_state(10).record_ok("w", guid="x")
    si.live_begin(10, "9", total_oneway=5, total_twoway=5, worker_tag="w",
                  worker_ip="")
    eq(si.live_state(10).total_sent(), 0,
       "a card that was never posted is replaced, not continued")
    si._live.clear()


def test_zero_two_way_account():
    """An account with NO chats: the two-way bar must read 0/0 and the run
    must start (and stay) in ONE-WAY."""
    st = sp.PhaseState([0] * 10, [], max_switches=3, linear=True)
    eq(st.phase, sp.PHASE_ONEWAY, "no two-way contacts -> start in ONE-WAY")
    st.record_ok("w")
    body = _render(st)
    ok("0/0" in body, f"two-way bar reads 0/0\n{body}")
    eq(st.stats[sp.PHASE_ONEWAY]["sent"], 1, "the send is tallied as one-way")


def test_legacy_phase_machine_untouched():
    """The old non-linear PhaseState behaviour must be unchanged (other tests
    and the rotation rules still rely on it)."""
    st = sp.PhaseState(["a", "b"], ["c"], max_switches=3)
    eq(st.phase, sp.PHASE_ONEWAY, "legacy: starts in ONE-WAY")
    eq(st.queue(), ["a", "b"], "legacy: queue is the current phase only")
    st.record_ok("w")
    eq(st.stats[sp.PHASE_ONEWAY]["sent"], 1, "legacy: bucket from the phase")
    eq(st.phase, sp.PHASE_ONEWAY, "legacy: the phase does NOT auto-advance")


# --------------------------------------------------------------------------- #
# THE FINAL REPORT across server switches.
#
# The owner's complaint: "after all the workers finished, no end report — three
# switches happened". live_finish() POPS the live state, and it was called at
# the end of EVERY leg, including the leg that handed its work to a successor.
# So the per-server tally was destroyed mid-run, the resumed leg ran with no
# state at all (every record_ok silently dropped) and the LAST leg could post
# no final card. The fix keeps the state alive for the successor, and the final
# card totals the SERVERS — which is what the owner asked for.
# --------------------------------------------------------------------------- #
def _final(st, **kw):
    args = dict(phone="989122599264", state=st, elapsed=3600,
                clock="2026-12-10 01:28:10")
    args.update(kw)
    return sl.final_card(**args)


def _three_leg_run():
    """One run over three servers: 40 ok / 2 fail, then 30/3, then 20/1.

    Leg 1 and 2 are REMOTE, so each one's live_sync_remote ASSIGNS the phase
    buckets from its own job — exactly the overwrite that made a naive total
    report only the last leg.
    """
    si._live.clear()
    si.live_begin(21, "989122599264", total_oneway=ONEWAY_N,
                  total_twoway=TWOWAY_N, worker_tag="#W4_211",
                  worker_ip="1.1.1.1", fresh=True)
    si._live[21]["msg_id"] = 111          # the card was really posted
    si.live_sync_remote(21, worker_tag="#W4_211", total_ok=40, total_fail=2)

    # switch 1 -> the leg ends WITHOUT finishing the card, successor inherits it
    si.live_note_switch(21, "#W7_933", "2.2.2.2")
    si.live_begin(21, "989122599264", total_oneway=ONEWAY_N,
                  total_twoway=TWOWAY_N, worker_tag="#W7_933",
                  worker_ip="2.2.2.2", fresh=False)
    si.live_sync_remote(21, worker_tag="#W7_933", total_ok=30, total_fail=3)

    # switch 2
    si.live_note_switch(21, "#W7_973", "3.3.3.3")
    si.live_begin(21, "989122599264", total_oneway=ONEWAY_N,
                  total_twoway=TWOWAY_N, worker_tag="#W7_973",
                  worker_ip="3.3.3.3", fresh=False)
    si.live_sync_remote(21, worker_tag="#W7_973", total_ok=20, total_fail=1)
    return si.live_state(21)


def test_final_card_totals_every_server():
    st = _three_leg_run()
    body = _final(st)
    ok("• Sent    : 90 · Fail 6" in body,
       f"the headline is the SUM of all three servers (40+30+20)\n{body}")
    ok("#W4_211 : 40 ok · 2 fail" in body, "server 1 line")
    ok("#W7_933 : 30 ok · 3 fail" in body, "server 2 line")
    ok("#W7_973 : 20 ok · 1 fail" in body, "server 3 line")
    ok("--| per server (3)" in body, "all three servers are listed")
    ok("• Best    : #W4_211 (40 ok)" in body,
       "the best server is named once there is more than one")
    si._live.clear()


def test_final_card_counts_the_switches():
    st = _three_leg_run()
    ok("• Switches: 2/3" in _final(st),
       "the switch counter survives the legs instead of resetting to 0")
    si._live.clear()


def test_final_card_hides_a_split_it_cannot_know():
    """A remote leg reports only its own job, so after a switch the one-way /
    two-way buckets describe the LAST leg. Printing them next to a total of 90
    would contradict it, so the split says '-' instead."""
    st = _three_leg_run()
    body = _final(st)
    ok("• Split   : -" in body, f"the unknowable split is '-'\n{body}")
    ok("One-way :" not in body, "no misleading per-phase number is printed")
    si._live.clear()


def test_single_server_run_still_shows_the_split():
    """Nothing is taken away from the normal case: one server, real numbers."""
    st = _state()
    for g in RECIPIENTS[:50]:
        st.record_ok("#W4_211", guid=g)
    body = _final(st)
    ok("• Sent    : 50 · Fail 0" in body, "total is right")
    ok("• Two-way : 44 sent · 0 fail" in body, "two-way split still shown")
    ok("• One-way : 6 sent · 0 fail" in body, "one-way split still shown")
    ok("• Best" not in body, "no 'best server' line for a single server")


def test_final_card_with_no_server_tally():
    """Belt and braces: an empty per_worker falls back to the phase buckets
    instead of reporting zero."""
    st = _state()
    st.stats[sp.PHASE_TWOWAY]["sent"] = 7
    st.per_worker = {}
    body = _final(st)
    ok("• Sent    : 7 · Fail 0" in body, "falls back to the bucket total")
    ok("no per-server tally" in body, "and says the tally is missing")


def test_live_total_never_under_reports_after_a_switch():
    """The live card's last edit and the final card must not disagree."""
    st = _three_leg_run()
    body = _render(st)
    ok("90 ok · 6 fail" in body,
       f"the live Total line also shows the whole run\n{body}")
    si._live.clear()


def test_orphan_card_is_never_inherited_by_a_new_run():
    """live_finish is skipped on a handover, so an entry can survive if the
    successor never started. A BRAND-NEW send must not continue it with the
    old run's counters."""
    si._live.clear()
    si.live_begin(22, "9", total_oneway=5, total_twoway=5, worker_tag="w",
                  worker_ip="", fresh=True)
    si._live[22]["msg_id"] = 999
    si.live_sync_remote(22, worker_tag="w", total_ok=40, total_fail=2)
    eq(si.live_state(22).total_sent(), 40, "the stale run had 40 sends")

    # a successor leg (resume / post-switch) INHERITS it
    si.live_begin(22, "9", total_oneway=5, total_twoway=5, worker_tag="w",
                  worker_ip="", fresh=False)
    eq(si._live[22]["msg_id"], 999, "a resume keeps the same card")
    eq(si.live_state(22).total_sent(), 40, "and keeps its counters")

    # a brand-new send does NOT
    si.live_begin(22, "9", total_oneway=5, total_twoway=5, worker_tag="w",
                  worker_ip="", fresh=True)
    eq(si._live[22]["msg_id"], None, "a fresh send starts a NEW card")
    eq(si.live_state(22).total_sent(), 0, "with zeroed counters")
    eq(si.live_state(22).per_worker, {}, "and an empty server tally")
    si._live.clear()


def main():
    if "--selftest" not in sys.argv:
        print("usage: send_card_test.py --selftest")
        return 0
    for fn in (test_the_reported_card_is_now_honest,
               test_stage_moves_to_one_way,
               test_card_shows_two_bars_with_counts,
               test_bar_fills_per_block_not_globally,
               test_guid_split_survives_a_cursor_reset,
               test_remote_totals_split_at_the_boundary,
               test_old_worker_without_twoway_count,
               test_switch_keeps_the_same_card,
               test_a_fresh_run_still_gets_a_new_card,
               test_zero_two_way_account,
               test_legacy_phase_machine_untouched,
               test_final_card_totals_every_server,
               test_final_card_counts_the_switches,
               test_final_card_hides_a_split_it_cannot_know,
               test_single_server_run_still_shows_the_split,
               test_final_card_with_no_server_tally,
               test_live_total_never_under_reports_after_a_switch,
               test_orphan_card_is_never_inherited_by_a_new_run):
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
