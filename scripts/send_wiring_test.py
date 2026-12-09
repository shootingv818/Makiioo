#!/usr/bin/env python3
"""
🔗 send wiring test — is the RESTORED send behaviour connected to bot.py?
=========================================================================

The phase split (one-way first) was removed at the owner's request. The order
is now send_order's own: ALL two-way contacts first (by last-seen), then all
one-way — enforced in send_order.build by a `has_chat`-first sort key. Server
rotation is the simple rule: `max_errors` consecutive failures -> 3-min wait ->
next server -> continue, up to the budget, then give up.

This test proves the WIRING of that restored behaviour and that the removed
phase logic is really gone from bot.py / worker_api.py.

  python3 scripts/send_wiring_test.py --selftest
"""
import ast
import os
import sys
import types as _t

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _sub in ("", "core", "rubika", "workers", "status"):
    p = os.path.join(_ROOT, _sub) if _sub else _ROOT
    if p not in sys.path:
        sys.path.insert(0, p)


def _stub(name, **attrs):
    if name in sys.modules:
        return
    m = _t.ModuleType(name)
    for k, v in attrs.items():
        setattr(m, k, v)
    sys.modules[name] = m


_stub("dotenv", load_dotenv=lambda *a, **k: None, find_dotenv=lambda *a, **k: "")
_rubpy = _t.ModuleType("rubpy")
_rubpy.__path__ = []
_rubpy.Client = object
sys.modules.setdefault("rubpy", _rubpy)
_stub("rubpy.types", Update=object)
_stub("rubpy.crypto", Crypto=object)
_stub("rubpy.sessions", SQLiteSession=object, StringSession=object)

BOT = os.path.join(_ROOT, "bot_app", "bot.py")
WAPI = os.path.join(_ROOT, "workers", "worker_api.py")
SRC = open(BOT, encoding="utf-8").read()
WSRC = open(WAPI, encoding="utf-8").read()
TREE = ast.parse(SRC)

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


def _fn(src, name):
    for n in ast.walk(ast.parse(src)):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name:
            return ast.get_source_segment(src, n) or ""
    return ""


# --------------------------------------------------------------------------- #
# 1. The phase split is GONE
# --------------------------------------------------------------------------- #
def test_phase_logic_removed():
    for token in ("_phase_order(", "twoway_from", "phases_on", "can_jump",
                  "SEND PHASE CHANGE", "ONE-WAY BLOCKED", "go_twoway"):
        eq(SRC.count(token), 0, f"bot.py no longer references {token!r}")
    for token in ("twoway_from", "phase_order", "split_recipients",
                  "SEND PHASE CHANGE", "oneway_ok"):
        eq(WSRC.count(token), 0, f"worker_api.py no longer references {token!r}")


# --------------------------------------------------------------------------- #
# 2. Order comes straight from send_order (two-way first), on every path
# --------------------------------------------------------------------------- #
def test_every_path_uses_send_order_directly():
    # each prepare/order helper builds recipients as a plain list of the
    # send_order-ordered guids — no re-phasing in between.
    ok(SRC.count('[r["guid"] for r in ordered]') >= 4,
       "all local send paths use send_order's order verbatim")
    # worker builds the same way and no longer splits
    ok('recipients = [r["guid"] for r in ordered]' in WSRC,
       "worker uses send_order's order verbatim")


def test_send_order_has_chat_first():
    import send_order as so
    src = open(os.path.join(_ROOT, "rubika", "send_order.py"), encoding="utf-8").read()
    ok('0 if r["has_chat"] else 1' in src,
       "build() sorts has_chat (two-way) ahead of one-way")
    # and the sort key keeps presence order WITHIN each group
    body = _fn(src, "build")
    ok(body.index('has_chat') < body.index('_TIER_INDEX'),
       "has_chat is a higher-priority sort key than the presence tier")


# --------------------------------------------------------------------------- #
# 3. Simple server switch is wired into run_send
# --------------------------------------------------------------------------- #
def test_server_switch_wired():
    b = _fn(SRC, "run_send")
    ok("_rotate_in_place(" in b, "run_send calls the simple rotation helper")
    ok("_SWITCHED_REASON" in b, "a switched leg ends with the switch marker")
    r = _fn(SRC, "_rotate_in_place")
    ok("SWITCH_PAUSE_SEC" in r, "it waits the 3-minute gap")
    ok("auto_rotate" in r, "it performs the move via the proven transfer chain")
    ok("_do_resume" in r, "and resumes the remaining list on the new server")
    ok("switches_used" in r and "_rotation_max" in r,
       "it respects the switch budget and gives up when spent")
    # the switched leg must NOT also trigger the manual resume panel
    o = _fn(SRC, "_offer_resume_after_send")
    ok("_SWITCHED_REASON" in o and "return" in o,
       "a switched run skips the manual transfer panel")


def test_switch_after_max_errors():
    # rotation triggers off the same consecutive-error cap the loop already
    # uses (hit_max), not a separate hard-coded number.
    b = _fn(SRC, "run_send")
    ok("attempt_fail >= max_errors" in b, "hit_max uses max_errors (owner-set)")
    ok("switch_mode" in b, "rotation is gated by switch_mode")
    ok("_rotation_enabled()" in b, "switch_mode reads the enabled flag")


def test_rotation_budget_setting():
    import send_rotate
    send_rotate.set_max_switches(3)
    eq(send_rotate.max_switches(), 3, "budget tunable (default 3)")
    send_rotate.set_max_switches(0)
    eq(send_rotate.max_switches(), 0, "0 disables rotation")
    send_rotate.set_max_switches(3)


def test_no_more_fifty_message_spam():
    eq(SRC.count("SEND_LOG_EVERY"), 0, "the every-50 spam is gone")
    for fname in ("run_send", "run_send_remote"):
        b = _fn(SRC, fname)
        ok("live_begin" in b, f"{fname} starts the live card")
        ok("live_finish" in b, f"{fname} finishes the live card")


def test_live_card_is_sized_from_the_real_split():
    """The card must know how many recipients are two-way, or it tallies
    one-way sends as two-way (44 real two-way contacts were reported as
    "Two-way : 100 sent")."""
    b = _fn(SRC, "run_send")
    ok("twoway_guids(client)" in b,
       "run_send reads the REAL two-way guid set for the card")
    ok("set_split(" in b, "run_send tells the card which guids are two-way")
    ok("guid=guid" in b, "run_send tallies each result against its recipient")

    r = _fn(SRC, "run_send_remote")
    ok('res.get("twoway")' in r,
       "run_send_remote takes the two-way count from the worker")
    ok("total_oneway=max(0, _tot - _tw)" in r,
       "run_send_remote sizes the one-way block honestly")
    ok("twoway_guids=set(guids[:_tw])" in r,
       "run_send_remote passes the two-way guids (list is two-way first)")


def test_remote_path_can_switch_servers():
    """run_send_remote had NO rotation: _rotate_in_place was called only from
    run_send, so a send running on a worker could only cool down and retry the
    same IP ("COOLDOWN — 5 min pause / Round 1", never a switch)."""
    r = _fn(SRC, "run_send_remote")
    ok("_rotate_in_place(" in r, "the remote path rotates servers")
    ok("_rotation_enabled()" in r, "it honours the rotation toggle")
    ok("_SWITCHED_REASON" in r, "a switch ends this leg cleanly")
    ok("guids[ok + fail:]" in r,
       "it resumes from the exact remaining slice (nobody is messaged twice)")
    # the cooldown must still exist as the fallback when rotation is off
    ok("COOLDOWN" in r, "the old cooldown remains as the fallback")


def test_fresh_miner_sent_recording_is_wired():
    """Fresh Miner records confirmed sends through the SAME hook as Pool Brain.
    The engine passes fm_job_id in the send payload; both send loops must read
    it and mark the fresh contact sent, or sent-tracking silently never fires
    (fm_contacts.sent stuck at 0, global ledger never mirrored)."""
    for fname in ("run_send", "run_send_remote"):
        b = _fn(SRC, fname)
        ok('payload.get("fm_job_id")' in b,
           f"{fname} reads fm_job_id from the payload")
        ok("fresh_db" in b and "mark_sent" in b,
           f"{fname} records the confirmed send into fresh_db")
    # the engine must actually SET the key it relies on
    eng = open(os.path.join(_ROOT, "rubika", "fresh_miner.py"),
               encoding="utf-8").read()
    ok('"fm_job_id": job_id' in eng,
       "the engine passes fm_job_id into the send payload")
    # remote confirmed-sends come from the worker's sent_guids, same as pool
    rb = _fn(SRC, "run_send_remote")
    ok("sent_guids" in rb, "remote recording uses the worker's sent_guids")


def test_fresh_miner_ui_is_wired():
    """The engine is useless if no button reaches it. Prove the panel entry
    replaced the old Add Contacts, both models are present, every callback and
    text step is registered, and the stop passes the bot module so the send
    phase halts too."""
    # the old entry is gone, the new one is in the accounts menu
    acc = _fn(SRC, "section_accounts_cb")
    ok('b"fmine"' in acc, "accounts menu offers Fresh Miner")
    ok('b"contacts"' not in acc,
       "the old Add Contacts button was removed from the accounts menu")
    # both models exist, with all three send methods incl. File + Caption
    for data in ('b"fmine"', 'b"fm_solo"', 'b"fm_fleet"', 'b"fmgo"',
                 'b"fmmode_marker"', 'b"fmmode_text"', 'b"fmmode_file"'):
        ok(f"data={data}" in SRC, f"callback {data} is registered")
    # the file method is offered only when a file is set, and the engine
    # handles mode=="file" by uploading via caption_file first
    q = _fn(SRC, "handle_fm_quota")
    ok("caption_file" in q and "fmmode_file" in q,
       "the File+Caption option appears when a file is set")
    eng = open(os.path.join(_ROOT, "rubika", "fresh_miner.py"),
               encoding="utf-8").read()
    ok('mode == "file"' in eng and "upload_for_account" in eng,
       "the engine uploads the file (caption_file) for the file method")
    for pat in ('b"fmpick_(', 'b"fmsel_(', 'b"fmstop_('):
        ok(f"pattern={pat}" in SRC, f"pattern handler {pat} is registered")
    # the text-input steps are routed by the dispatcher
    for step in ("await_fm_prefix", "await_fm_quota", "await_fm_text"):
        ok(SRC.count(step) >= 2, f"dispatcher routes {step}")
    # launch calls the real engine; stop passes the bot module
    launch = _fn(SRC, "_fm_launch")
    ok("fresh_miner" in launch and "start_job" in launch,
       "_fm_launch starts the real Fresh Miner engine")
    stop = _fn(SRC, "fm_stop_cb")
    ok("request_stop" in stop and "bot=" in stop,
       "stopping passes the bot module so stop_flags halt the send phase too")
    # one-worker-one-account guard present in the fleet select
    fsel = _fn(SRC, "fm_sel_cb")
    ok("session conflict" in fsel, "fleet select enforces one account per worker")


def test_worker_reports_the_twoway_count():
    try:
        with open(os.path.join(_ROOT, "workers", "worker_api.py"),
                  encoding="utf-8") as fh:
            wsrc = fh.read()
    except OSError:
        ok(False, "worker_api.py readable")
        return
    ok('"twoway": _twoway_n' in wsrc,
       "/send/start reports the size of the two-way block")
    ok('_stats.get("twoway")' in wsrc,
       "the count comes from send_order's own stats")


# --------------------------------------------------------------------------- #
# Worker code provenance. `Workers → Update All` pulls worker code from
# config.GIT_REPO_URL / config.GIT_BRANCH on the WORKER box, not from the
# master's checkout. Both default to another repo and to `main`, so a master
# running a feature branch keeps shipping OLD code to every worker — and the
# worker is what actually orders and sends. This must be visible.
# --------------------------------------------------------------------------- #
def test_worker_source_is_surfaced():
    ok("def worker_source_rows" in SRC,
       "the configured worker source is reported")
    ok("def master_git_branch" in SRC, "the master's own branch is readable")
    b = _fn(SRC, "worker_source_rows")
    ok("GIT_REPO_URL" in b, "the repo the workers pull from is shown")
    ok("GIT_BRANCH" in b, "the branch the workers pull is shown")
    ok("MISMATCH" in b, "a branch mismatch is called out, not left silent")
    v = _fn(SRC, "w_versions_cb")
    ok("worker_source_rows()" in v, "the Versions card shows the source")
    ok("OLD" in v, "a worker on a different revision is flagged as OLD")


def test_update_command_uses_the_configured_branch():
    """Documents the mechanism the test above protects."""
    b = _fn(SRC, "_safe_worker_update_command")
    ok("git fetch --depth 1 origin {branch}" in b,
       "the worker update fetches the CONFIGURED branch")
    ok("config.GIT_BRANCH" in b, "that branch comes from config.GIT_BRANCH")


# --------------------------------------------------------------------------- #
# The final report must span the WHOLE run, switches included.
#
# live_finish() POPS the live state. It used to run at the end of every leg,
# including the leg that handed its work to a successor, which destroyed the
# per-server tally mid-run, left the resumed leg stateless (record_ok silently
# dropped) and meant the last leg posted no final card at all.
# --------------------------------------------------------------------------- #
def test_a_handover_leg_does_not_close_the_card():
    for fname in ("run_send", "run_send_remote"):
        b = _fn(SRC, fname)
        ok("if reason != _SWITCHED_REASON:" in b,
           f"{fname} skips live_finish on a handover")
        # and the guard must actually wrap the CALL, not just sit near it.
        # Matched on the qualified call so a mention in a comment cannot
        # satisfy this (the first version of this check did exactly that).
        i_guard = b.find("if reason != _SWITCHED_REASON:")
        i_fin = b.find("_si.live_finish(")
        ok(0 <= i_guard < i_fin,
           f"{fname}: the guard precedes the live_finish call, so it wraps it")


def test_only_a_continuation_inherits_the_card():
    """The orphan guard: a brand-new send must never continue a card left open
    by a handover whose successor never started."""
    for fname in ("run_send", "run_send_remote"):
        b = _fn(SRC, fname)
        ok("fresh=not (payload.get(\"resume\")" in b,
           f"{fname} tells live_begin whether this run is fresh")
    r = _fn(SRC, "_do_resume")
    eq(r.count('"resume": True'), 3,
       "all three precise-resume payloads are marked as continuations")
    import send_integrate as _si
    import inspect
    src = inspect.getsource(_si.live_begin)
    ok("fresh" in src and "_live.pop(aid, None)" in src,
       "live_begin drops a stale entry when the run is fresh")


def test_final_card_adds_up_the_servers():
    import send_live as _sl
    import inspect
    src = inspect.getsource(_sl.final_card)
    ok("per_worker" in src, "the final card reads the per-server tally")
    ok("w_sent if servers else" in src,
       "the headline total is the SUM of the servers, with a bucket fallback")


def main():
    if "--selftest" not in sys.argv:
        print("usage: send_wiring_test.py --selftest")
        return 0
    for fn in (test_live_card_is_sized_from_the_real_split,
               test_remote_path_can_switch_servers,
               test_worker_reports_the_twoway_count,
               test_fresh_miner_sent_recording_is_wired,
               test_fresh_miner_ui_is_wired,
               test_worker_source_is_surfaced,
               test_update_command_uses_the_configured_branch,
               test_phase_logic_removed, test_every_path_uses_send_order_directly,
               test_send_order_has_chat_first, test_server_switch_wired,
               test_switch_after_max_errors, test_rotation_budget_setting,
               test_no_more_fifty_message_spam,
               test_a_handover_leg_does_not_close_the_card,
               test_only_a_continuation_inherits_the_card,
               test_final_card_adds_up_the_servers,
               ):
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
