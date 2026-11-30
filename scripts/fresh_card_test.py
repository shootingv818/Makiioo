"""
⛏ Fresh Miner card — the invariants the send card did NOT have.
================================================================

The send card reported "Two-way : 100 sent" for an account with 44 two-way
contacts, because it was handed a block size of 0 and nothing stopped a
counter from exceeding its own block. These tests exist so the same class of
lie cannot appear here.

Chain under test:   sent <= queued <= fresh <= verified <= mined

  python3 scripts/fresh_card_test.py --selftest
"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_ROOT, "rubika"))

import fresh_live as fl  # noqa: E402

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


def _card(**kw):
    args = dict(phone="989389226350", worker_tag="#W9_125",
                worker_ip="45.38.60.138", prefix="0913", target=100,
                clock="2026-11-29 18:22:05", elapsed=252)
    args.update(kw)
    return fl.render_live(**args)


# --------------------------------------------------------------------------- #
def test_grades_are_disjoint_and_sum_to_fresh():
    g = {"online": 9, "today": 41, "recently": 18}
    eq(fl.fresh_total(g), 68, "fresh = union of the three grades")
    eq(fl.fresh_total({}), 0, "no grades -> 0")
    eq(fl.fresh_total({"online": -5, "today": 10}), 10,
       "a negative grade cannot reduce the union")


def test_verified_never_exceeds_mined():
    c = fl.clamp_counts(mined=100, verified=500)
    eq(c["verified"], 100, "verified is capped at mined")
    eq(c["pending"], 0, "no negative pending")


def test_fresh_never_exceeds_verified():
    """The bug shape that broke the send card: a bucket bigger than its block."""
    c = fl.clamp_counts(mined=100, verified=40,
                        grades={"online": 30, "today": 40, "recently": 30})
    eq(c["fresh"], 40, "fresh is capped at what was actually verified")
    eq(sum(c["grades"].values()), 40, "the grades are scaled, not dropped")
    ok(c["grades"]["online"] > 0, "the hottest grade survives the scaling")


def test_sent_never_exceeds_queued():
    c = fl.clamp_counts(mined=200, verified=200,
                        grades={"online": 10, "today": 50, "recently": 40},
                        queued=100, sent=150, fail=30)
    eq(c["queued"], 100, "queued is capped at fresh")
    eq(c["attempted"], 100, "attempts are capped at queued")
    eq(c["sent"] + c["fail"], 100, "ok+fail still adds up after clamping")
    ok(c["fail"] > 0, "the failure ratio is preserved when clamping")


def test_queued_never_exceeds_fresh():
    c = fl.clamp_counts(mined=50, verified=50,
                        grades={"online": 1, "today": 2, "recently": 3},
                        queued=999)
    eq(c["queued"], 6, "only verified-fresh contacts can be queued")


def test_zero_state_is_safe():
    c = fl.clamp_counts()
    eq(c["fresh"], 0, "empty state has no fresh")
    body = _card(target=0, mined=0, verified=0)
    ok("0/0" in body, "a zero denominator renders without crashing")
    # the live card now carries RAW counters only; the `—` guarantee for
    # ratios lives on the report card (see test_report_zero_state_safe).
    ok("Probes : 0" in body, "a fresh start shows zero probes, not a blank")
    ok("/ contact" not in body,
       "no ratio is invented before anything has been built")


def test_bars_never_overflow():
    for done, total in ((5, 0), (500, 100), (-5, 10), (0, 0)):
        bar = fl._bar(done, total)
        eq(len(bar), 12, f"bar width stays fixed for {done}/{total}")
        ok(bar.count("█") <= 10, f"bar never exceeds full for {done}/{total}")


def test_all_three_bars_present_together():
    """The owner's requirement: ONE card, mine + verify + send side by side."""
    body = _card(mined=340, verified=300,
                 grades={"online": 9, "today": 41, "recently": 18},
                 queued=0, probes=1180, scans=3, batch_no=4,
                 stage=fl.ST_VERIFY)
    for want in ("⛏ Mine", "🔍 Verify", "📤 Send", "🎯 Target"):
        ok(want in body, f"{want} is on the card")
    eq(body.count("["), 4, "four bars: target, mine, verify, send")
    eq(body.count("#fresh_miner"), 1, "ONE card, not three")
    for k in fl.GRADES:
        ok(fl.GRADE_LABEL[k] in body, f"{fl.GRADE_LABEL[k]} row is shown")


def test_grade_rows_always_show_all_three():
    body = _card(mined=10, verified=10, grades={"online": 0, "today": 0,
                                                "recently": 3})
    ok("Online now" in body and "Seen today" in body,
       "a zero grade is still shown, never hidden")


def test_mine_bar_tracks_the_current_batch():
    b1 = _card(mined=40, verified=0, batch_no=1, batch_size=100)
    ok("40/100" in b1, f"mine bar shows the batch filling\n{b1}")
    b2 = _card(mined=100, verified=0, batch_no=1, batch_size=100)
    ok("100/100" in b2, "a full batch reads 100/100, not 0/100")
    b3 = _card(mined=340, verified=0, batch_no=4, batch_size=100)
    ok("40/100" in b3 and "340 total" in b3,
       f"the running total is shown beside the batch\n{b3}")


def test_send_waits_before_handoff():
    body = _card(mined=100, verified=100,
                 grades={"online": 5, "today": 5, "recently": 5}, queued=0)
    ok("waiting for target" in body,
       "before handoff the send bar says it is waiting")


def test_finished_is_the_same_card():
    body = _card(mined=512, verified=512,
                 grades={"online": 14, "today": 61, "recently": 25},
                 queued=100, sent=98, fail=2, probes=1735, scans=5,
                 stage=fl.ST_DONE)
    ok("FINISHED" in body, "the final state is the same card")
    ok(body.startswith("| ✅ - #fresh_miner"),
       "reaching the target marks the card ✅")
    eq(body.count("#fresh_miner"), 1, "still ONE card at the end")


def test_target_reached_marks_success_only_when_met():
    short = _card(mined=100, verified=100,
                  grades={"online": 1, "today": 1, "recently": 1},
                  stage=fl.ST_DONE)
    ok(short.startswith("| ⛏ - #fresh_miner"),
       "falling short does NOT get the ✅ mark")


# --------------------------------------------------------------------------- #
# Cost split: the live card carries raw counters, the end-of-run report
# carries the ratios. "probes per FRESH contact" is meaningless on a small
# sample, so it must not appear live.
# --------------------------------------------------------------------------- #
def test_live_card_has_no_per_fresh_ratio():
    body = _card(mined=340, verified=300,
                 grades={"online": 9, "today": 41, "recently": 18},
                 probes=1180, scans=3, batch_no=4)
    ok("Per fresh" not in body,
       "the noisy per-fresh ratio is NOT on the live card")
    ok("Probes : 1,180" in body, "the raw probe count IS live")
    ok("Scans" in body, "the scan count is live")


def test_live_ratio_waits_for_a_sample():
    early = _card(mined=4, verified=0, probes=120)
    ok("/ contact" not in early,
       "with 4 contacts built no ratio is shown (it would be noise)")
    ok("Probes : 120" in early, "but the raw count is still shown")
    later = _card(mined=340, verified=300, probes=1180)
    ok("/ contact" in later, "with a real sample the ratio appears")


def test_report_card_carries_the_analysis():
    body = fl.render_report(
        phone="989389226350", prefix="0913", target=100,
        grades={"online": 14, "today": 61, "recently": 25},
        mined=512, verified=512, probes=1735, scans=5, batches=6,
        elapsed=2340, clock="2026-11-29 19:02:11", reason="target reached")
    for want in ("Per fresh", "Per contact", "On Rubika", "Fresh", "Overall",
                 "Probes spent", "Contacts built"):
        ok(want in body, f"the report carries {want}")
    ok(body.startswith("| 📊 - #fresh_miner_report"),
       "the report is its own card, posted once")
    ok("TARGET REACHED" in body, "it says the target was met")


def test_report_rates_are_facts_not_guesses():
    body = fl.render_report(
        phone="9", prefix="0913", target=100,
        grades={"online": 10, "today": 10, "recently": 0},
        mined=200, verified=200, probes=1000, scans=4)
    ok("20.0%" in body, "on-Rubika rate = 200/1000")
    ok("10.0%" in body, "fresh rate = 20/200")
    ok("2.0%" in body, "overall = 20/1000")


def test_report_is_honest_when_short():
    body = fl.render_report(
        phone="9", prefix="0913", target=100,
        grades={"online": 1, "today": 2, "recently": 3},
        mined=50, verified=50, probes=400, scans=2,
        reason="probe budget spent")
    ok(body.startswith("| ⚠ - #fresh_miner_report"),
       "falling short is marked ⚠, not 📊")
    ok("ENDED SHORT" in body, "it says it ended short")
    ok("probe budget spent" in body, "and why")


def test_report_zero_state_safe():
    body = fl.render_report(phone="9", target=100)
    ok("—" in body, "no division by zero anywhere")
    ok("0/100" in body, "a zero result renders")


def main():
    if "--selftest" not in sys.argv:
        print("usage: fresh_card_test.py --selftest")
        return 0
    for fn in (test_grades_are_disjoint_and_sum_to_fresh,
               test_verified_never_exceeds_mined,
               test_fresh_never_exceeds_verified,
               test_sent_never_exceeds_queued,
               test_queued_never_exceeds_fresh,
               test_zero_state_is_safe,
               test_bars_never_overflow,
               test_all_three_bars_present_together,
               test_grade_rows_always_show_all_three,
               test_mine_bar_tracks_the_current_batch,
               test_send_waits_before_handoff,
               test_finished_is_the_same_card,
               test_target_reached_marks_success_only_when_met,
               test_live_card_has_no_per_fresh_ratio,
               test_live_ratio_waits_for_a_sample,
               test_report_card_carries_the_analysis,
               test_report_rates_are_facts_not_guesses,
               test_report_is_honest_when_short,
               test_report_zero_state_safe):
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
