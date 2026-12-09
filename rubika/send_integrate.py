"""
🔗 send_integrate — the thin glue that wires the new send behaviour into the
EXISTING send engine, without rewriting it.
=============================================================================

bot.py's run_send / run_send_remote stay in charge of actually sending. This
module only answers the questions they now need to ask, and performs the
automatic transfer using the project's OWN chain:

  phase_split()        -> order recipients [one-way..., two-way...] + boundary
  phase_jump()         -> "5 consecutive errors in phase 1: skip to two-way"
  should_rotate()      -> "is this stop reason an IP problem (not a session)?"
  auto_rotate()        -> the automatic version of resume_relogin_cb
  live                 -> create/edit ONE pinned send card (no 50-message spam)
  note_auth_error()    -> precise auth code + raw body for curiosity mode

Reused, never re-implemented:
  send_order.classify()'s `mutual`      -> who is one-way vs two-way
  send_phase.PhaseState rules           -> the 5-streak / budget decisions
  send_rotate.auto_transfer()           -> worker_transfer + /session/import
  bot._do_resume()                      -> continue the remaining list
  auth_diag / account_conn.is_auth_error-> auth classification
"""
from __future__ import annotations

import asyncio
import time

import send_phase as sp
import send_live as sl
import send_rotate as srot
import auth_diag

# per-account live-card state: account_id -> {"msg_id", "started", "state"}
_live: dict = {}
# per-account rotation bookkeeping: account_id -> {"switches", "last_switch"}
_rot: dict = {}


# --------------------------------------------------------------------------- #
# 1. Phase ordering (called at PREPARE time, where the records still exist)
# --------------------------------------------------------------------------- #
def phase_split(records: list) -> tuple:
    """(ordered_guids, twoway_from) from send_order's records.

    One-way (no chat) first — keeping send_order's own ordering inside each
    group — then two-way. `twoway_from` is the index where two-way begins, so
    the engine can jump straight there.
    """
    one, two = sp.split_recipients(records)
    return (one + two), len(one)


def phase_of(idx: int, twoway_from: int) -> str:
    if twoway_from <= 0:
        return sp.PHASE_TWOWAY
    return sp.PHASE_ONEWAY if idx < twoway_from else sp.PHASE_TWOWAY


def phase_jump(idx: int, twoway_from: int, total: int):
    """5 consecutive errors happened. In phase 1 -> jump to the start of the
    two-way block (same server). Returns the new index, or None when there is
    nothing to jump to (already two-way, or no two-way contacts)."""
    if twoway_from <= 0:
        return None
    if idx >= twoway_from:
        return None
    if twoway_from >= total:
        return None
    return twoway_from


# --------------------------------------------------------------------------- #
# 2. Rotation decision + execution
# --------------------------------------------------------------------------- #
def budget() -> int:
    return srot.max_switches()


def switches_used(account_id: int) -> int:
    return int(_rot.get(int(account_id), {}).get("switches", 0))


def reset_rotation(account_id: int) -> None:
    _rot.pop(int(account_id), None)
    srot.clear_tried(account_id)


def should_rotate(account_id: int, *, dead: bool, reason: str) -> bool:
    """Rotate only when a DIFFERENT IP could plausibly help.

    * a dead/invalid session -> NEVER (the session is the problem, not the IP;
      learned from the 2026-11-20 run where 4 accounts died in a row)
    * a manual stop          -> never
    * budget exhausted       -> no
    """
    if dead:
        return False
    r = (reason or "").lower()
    if not r:
        return False
    if "manual stop" in r or "session invalid" in r or "re-login" in r:
        return False
    if auth_diag.classify_auth(reason):
        return False                      # any auth flavour: rotation is futile
    return switches_used(account_id) < budget()


async def auto_rotate(bot, account_id: int, phone: str, *, reason: str,
                      resume_at: int = 0) -> bool:
    """Move the account to the next untried server and report it. Returns True
    when the transfer succeeded (the caller then resumes the remaining list),
    False otherwise.

    The 3-minute pause and the "switch N/total" announcement are the CALLER's
    job (run_send's _rotate_in_place) so they are not duplicated here; this
    just performs the move and posts the from→to card.
    """
    aid = int(account_id)
    st = _rot.setdefault(aid, {"switches": 0, "last_switch": 0.0})
    n = st["switches"] + 1
    total = budget()

    acc = None
    try:
        acc = bot.db.get_account(aid)
    except Exception:  # noqa: BLE001
        acc = None
    from_tag, from_ip = srot.current_server(acc)

    # seed the tried list exactly like the manual flow does
    try:
        rec = bot.db.get_paused_send(aid)
        payload_tried = (rec or {}).get("payload", {}).get("tried_workers") or []
    except Exception:  # noqa: BLE001
        payload_tried = []
    srot.prime_tried(aid, acc, payload_tried)

    res = await srot.auto_transfer(bot, aid, phone)
    if not res.get("ok"):
        await _safe_log(bot, sl.switch_failed_card(
            n=n, total=total, phone=phone, error=res.get("error", "unknown"),
            clock=bot.now()))
        if res.get("exhausted"):
            st["switches"] = total        # nothing left: stop trying
        return False

    st["switches"] = n
    st["last_switch"] = time.time()
    await _safe_log(bot, sl.switch_card(
        n=n, total=total, phone=phone, reason=reason or "consecutive send errors",
        from_tag=from_tag, from_ip=from_ip, to_tag=res.get("tag", ""),
        to_ip=res.get("ip", ""), resume_at=resume_at, clock=bot.now()))
    _rot[aid]["pending_verdict"] = {"n": n, "total": total,
                                    "tag": res.get("tag", ""),
                                    "ip": res.get("ip", "")}
    return True


async def report_switch_result(bot, account_id: int, phone: str, *,
                               ok_after: int, fail_after: int) -> None:
    """After the resumed run has produced its first results, say whether the
    switch actually helped — the per-IP vs per-account datum."""
    aid = int(account_id)
    pend = _rot.get(aid, {}).pop("pending_verdict", None)
    if not pend:
        return
    await _safe_log(bot, sl.switch_result_card(
        n=pend["n"], total=pend["total"], phone=phone, worker_tag=pend["tag"],
        worker_ip=pend["ip"], ok_after=ok_after, fail_after=fail_after,
        clock=bot.now()))


# --------------------------------------------------------------------------- #
# 3. Live send card (replaces the every-50-recipients spam)
# --------------------------------------------------------------------------- #
def live_begin(account_id: int, phone: str, *, total_oneway: int,
               total_twoway: int, worker_tag: str, worker_ip: str,
               tag: str = "", twoway_guids=None, fresh: bool = False) -> None:
    aid = int(account_id)
    # ORPHAN GUARD. The card below is continued across a server switch, and
    # live_finish() is deliberately NOT called on the leg that handed its work
    # over — so an entry can survive if that successor never started (a dead
    # session, a marker that vanished, "nothing to continue"). A BRAND-NEW send
    # must never inherit it: `fresh` drops the stale entry, which costs one
    # abandoned log message, instead of reporting the new run with the old
    # run's counters. Only a resume/switch leg passes fresh=False.
    if fresh:
        _live.pop(aid, None)
    # LINEAR: the engine sends ONE list, two-way block first. The card only
    # labels and counts it, so the two blocks must be sized honestly here —
    # passing total_oneway=0 is what made every one-way send show up as
    # two-way and pinned the Stage line to TWO-WAY.
    state = sp.PhaseState([0] * max(0, int(total_oneway)),
                          [0] * max(0, int(total_twoway)),
                          max_switches=budget(), linear=True)
    if twoway_guids:
        state.set_split(twoway_guids)

    # CONTINUATION (resume / server switch): a card that is still open means
    # the previous leg never finished — live_finish() pops the entry at the end
    # of every run. Reuse that SAME message and keep the counters already
    # shown. Replacing it is what made a switch look like the card had frozen:
    # msg_id went back to None, so a brand-new card was posted and the old one
    # was abandoned mid-run.
    prev = _live.get(aid)
    if prev is not None and prev.get("msg_id") is not None:
        old = prev["state"]
        state.stats = old.stats
        state.per_worker = old.per_worker
        state.switches = old.switches
        state.oneway_blocked = old.oneway_blocked
        state.cursor = old.total_sent() + old.total_fail()
        if state.twoway_set is None:
            state.twoway_set = old.twoway_set
        if not state.two_way and old.two_way:
            state.two_way = old.two_way
            state.one_way = old.one_way
        state._sync_linear_phase()
        prev.update({"state": state, "worker_tag": worker_tag,
                     "worker_ip": worker_ip, "dirty": True})
        return

    _live[aid] = {"msg_id": None, "started": time.time(), "state": state,
                  "phone": phone, "tag": tag, "worker_tag": worker_tag,
                  "worker_ip": worker_ip, "last_edit": 0.0, "dirty": True}


async def post_scan_check(bot, account_id: int, phone: str, *, tag: str = "",
                          worker_tag: str = "", worker_ip: str = "",
                          recipients: int = 0, twoway_in_list: int = 0,
                          pv_chats=None, scan=None,
                          full_scan: bool = True) -> None:
    """Post the owner's two-way CHECK card, once per run, next to the live card.

    Thin by design, like the rest of this module: the numbers are handed in by
    the caller (which already has them for the live card's two bars) and the
    rendering is send_live's. Never raises — a failed check card must not stop
    a send.
    """
    await _safe_log(bot, sl.scan_card(
        phone=phone, tag=tag, worker_tag=worker_tag, worker_ip=worker_ip,
        recipients=recipients, twoway_in_list=twoway_in_list,
        pv_chats=pv_chats, scan=scan, full_scan=full_scan, clock=bot.now()))


def live_state(account_id: int):
    rec = _live.get(int(account_id))
    return rec["state"] if rec else None


def live_set_server(account_id: int, worker_tag: str, worker_ip: str) -> None:
    rec = _live.get(int(account_id))
    if rec:
        rec["worker_tag"] = worker_tag
        rec["worker_ip"] = worker_ip
        rec["dirty"] = True


def live_alive(account_id: int) -> bool:
    """Is the live card still open for this account? A server switch tears the
    send loop down and resumes it, and the resumed leg used to call live_begin
    again (or not at all), which is why the card looked frozen after a switch."""
    return int(account_id) in _live


def live_note_switch(account_id: int, worker_tag: str, worker_ip: str) -> None:
    """Keep the SAME card across a server switch: count the switch, clear the
    error streak and repoint the worker line, without resetting any counter."""
    rec = _live.get(int(account_id))
    if not rec:
        return
    try:
        rec["state"].note_switch()
    except Exception:  # noqa: BLE001
        pass
    rec["worker_tag"] = worker_tag or rec.get("worker_tag") or "local"
    rec["worker_ip"] = worker_ip or ""
    rec["dirty"] = True


def live_sync_remote(account_id: int, *, worker_tag: str,
                     oneway_ok=None, oneway_fail=None,
                     twoway_ok=None, twoway_fail=None,
                     total_ok=0, total_fail=0, phase=None) -> None:
    """Mirror a remote job's counters into the live card.

    The worker reports its own per-phase tallies; when it is an OLD worker that
    does not, we fall back to the cumulative ok/fail so the card still shows
    real numbers instead of zeros.
    """
    rec = _live.get(int(account_id))
    if not rec:
        return
    st = rec["state"]
    # In linear mode the Stage is derived from the cursor below, so a remote
    # `phase` field is ignored: an old worker still reporting the retired
    # phase machine must not drag the card back to the wrong block.
    if not st.linear and phase in (sp.PHASE_ONEWAY, sp.PHASE_TWOWAY):
        if phase == sp.PHASE_TWOWAY and st.phase == sp.PHASE_ONEWAY:
            st.oneway_blocked = True
        st.phase = phase
    if oneway_ok is None and twoway_ok is None:
        # The worker sends ONE list, two-way block first, and reports only
        # cumulative ok/fail. So split those totals at the known boundary
        # instead of dumping everything into one bucket (which is what made the
        # card claim "Two-way : 100 sent" for an account with 44 two-way
        # contacts). Successes and failures are spread in the same proportion
        # across the boundary, which is exact for the finished block.
        done = int(total_ok or 0) + int(total_fail or 0)
        n_two = min(done, st.twoway_total)
        n_one = max(0, done - st.twoway_total)
        for bucket, n_block in ((sp.PHASE_TWOWAY, n_two), (sp.PHASE_ONEWAY, n_one)):
            if done <= 0:
                st.stats[bucket]["sent"] = 0
                st.stats[bucket]["fail"] = 0
                continue
            f_block = int(round(int(total_fail or 0) * (n_block / done)))
            f_block = min(f_block, n_block)
            st.stats[bucket]["sent"] = n_block - f_block
            st.stats[bucket]["fail"] = f_block
    else:
        st.stats[sp.PHASE_ONEWAY]["sent"] = int(oneway_ok or 0)
        st.stats[sp.PHASE_ONEWAY]["fail"] = int(oneway_fail or 0)
        st.stats[sp.PHASE_TWOWAY]["sent"] = int(twoway_ok or 0)
        st.stats[sp.PHASE_TWOWAY]["fail"] = int(twoway_fail or 0)
    st.cursor = int(total_ok or 0) + int(total_fail or 0)
    st._sync_linear_phase()
    tag = worker_tag or "local"
    st.per_worker[tag] = {"sent": int(total_ok or 0), "fail": int(total_fail or 0)}
    rec["worker_tag"] = tag
    rec["dirty"] = True


def live_mark(account_id: int) -> None:
    rec = _live.get(int(account_id))
    if rec:
        rec["dirty"] = True


async def live_push(bot, account_id: int, *, force: bool = False,
                    stopped: bool = False, min_gap: float = 5.0) -> None:
    """Create or edit the ONE live card. Throttled so a fast send cannot hit
    Telegram's edit rate limit."""
    aid = int(account_id)
    rec = _live.get(aid)
    if not rec:
        return
    if not force and not rec["dirty"]:
        return
    if not force and (time.time() - rec["last_edit"]) < min_gap:
        return
    body = sl.render_live(
        phone=rec["phone"], tag=rec["tag"], worker_tag=rec["worker_tag"],
        worker_ip=rec["worker_ip"], state=rec["state"],
        elapsed=int(time.time() - rec["started"]), clock=bot.now(),
        stopped=stopped)
    rec["last_edit"] = time.time()
    rec["dirty"] = False
    try:
        if rec["msg_id"] is None:
            m = await bot.bot.send_message(bot.config.LOG_GROUP_ID, body)
            rec["msg_id"] = getattr(m, "id", None)
        else:
            await bot.bot.edit_message(bot.config.LOG_GROUP_ID,
                                       rec["msg_id"], body)
    except Exception:  # noqa: BLE001 - 'not modified' and friends are harmless
        pass


async def live_finish(bot, account_id: int) -> None:
    """Final edit + the end-of-run summary (per-phase and per-server)."""
    aid = int(account_id)
    rec = _live.pop(aid, None)
    if not rec:
        return
    _live[aid] = rec                       # keep for the last edit
    await live_push(bot, aid, force=True, stopped=True)
    rec = _live.pop(aid, None)
    if not rec:
        return
    try:
        await bot.log(sl.final_card(
            phone=rec["phone"], state=rec["state"],
            elapsed=int(time.time() - rec["started"]), clock=bot.now()))
    except Exception:  # noqa: BLE001
        pass


# --------------------------------------------------------------------------- #
# 4. Precise auth reporting + curiosity capture
# --------------------------------------------------------------------------- #
async def note_auth_error(bot, exc, *, stage: str, phone: str,
                          worker_tag: str = "", worker_ip: str = "",
                          action: str = "") -> str:
    """Post the precise auth card and silently store the RAW body. Returns the
    auth code ("" when the error is not an auth failure)."""
    code = auth_diag.classify_auth(exc)
    try:
        import curiosity
        curiosity.record_error(exc, phone=phone, worker=worker_tag,
                               method=stage, note=code or "non-auth")
    except Exception:  # noqa: BLE001
        pass
    if not code:
        return ""
    await _safe_log(bot, auth_diag.diag_card(
        code=code, stage=stage, phone=phone, worker_tag=worker_tag,
        worker_ip=worker_ip, raw=str(exc)[:200], action=action,
        clock=bot.now()))
    return code


async def _safe_log(bot, text) -> None:
    try:
        await bot.log(text)
    except Exception:  # noqa: BLE001
        pass
