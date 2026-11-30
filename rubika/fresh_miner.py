"""
⛏ Fresh Miner — the async engine.
==================================

Builds brand-new contacts from a phone prefix, keeps the ones Rubika shows as
currently active, and hands each account's own slice to the send engine
hottest-first.

    SOLO    one account
    FLEET   several accounts, at most ONE per worker, in parallel

Every decision lives in fresh_core (pure, fully unit-tested); every durable
fact lives in fresh_db. This module is only the plumbing: it talks to Rubika
through the project's existing primitives and posts the cards.

THE OWNER'S RULES, as decided
-----------------------------
 1. each account sends as soon as ITS OWN quota is filled   (decision 1)
 2. an account that falls short sends what it has           (decision 2)
 3. freshness is graded ONCE — no re-scan before sending    (decision 3)
 4. the verify batch is a fixed 100; the settle wait fixed   (decision 4)
 5. "fresh" uses the SAME scan the normal send uses          (decision 5)
 6. one quota number for every selected account              (decision 6)
 7. stale contacts are left in the address book              (decision 7)
 8. probe speed is the project's existing discovery delay    (decision 8)

INHERITED FROM POOL BRAIN (not reinvented)
------------------------------------------
one worker = one account · deterministic affine numbers · atomic block lease
with a durable cursor · contact bound to its creator · never stop for one bad
account · only confirmed sends recorded · restart-safe · no account is silent.

NOTHING IS EVER SILENT
----------------------
Every failure path posts a precise card (fresh_live.card_*). An account that
finds nothing, a worker with old code, a dead session, an impossible job — all
say so, with the reason and what to do. A silent zero is the one outcome this
module is written to make impossible.

MINE and VERIFY run CONCURRENTLY per account: while one batch is being graded
the next is already being built.
"""
from __future__ import annotations

import asyncio
import time

import fresh_core as fc
import fresh_db as fdb
import fresh_live as fl

# live job control: job_id -> {"stop": bool, "owner_id": int, "started": float,
#                              "msg_id": int|None, "dirty": bool}
JOBS: dict = {}


# --------------------------------------------------------------------------- #
# helpers that keep this module independent of bot.py's globals
# --------------------------------------------------------------------------- #
def _ctl(job_id: int) -> dict:
    return JOBS.setdefault(int(job_id), {
        "stop": False, "started": time.time(), "msg_id": None,
        "dirty": True, "last_edit": 0.0, "owner_id": 0})


def request_stop(job_id: int, bot=None) -> None:
    """Scenario 15: a manual stop halts mining, verifying AND sending.

    The mine/verify loops watch this job's own stop flag. The SEND phase,
    though, is the project's run_send/run_send_remote, which only react to
    bot.stop_flags[account_id] (and a remote leg forwards that to the worker's
    /send/stop). So a stop MUST also raise stop_flags for every account in the
    job, or a send already in flight would keep going. This mirrors Pool Brain's
    pool_stop_cb, which sets both. `bot` is the bot module (passed by the panel
    callback); it is optional so offline tests can stop a job without it.
    """
    _ctl(job_id)["stop"] = True
    try:
        fdb.set_status(job_id, fdb.S_STOPPED)
    except Exception:  # noqa: BLE001
        pass
    if bot is not None:
        sf = getattr(bot, "stop_flags", None)
        if sf is not None:
            try:
                for r in fdb.list_accounts(job_id):
                    sf[int(r["account_id"])] = True
            except Exception:  # noqa: BLE001
                pass


def is_stopped(job_id: int) -> bool:
    return bool(_ctl(job_id).get("stop"))


async def _safe_log(bot, text) -> None:
    try:
        await bot.log(text)
    except Exception:  # noqa: BLE001
        pass


def _worker_of(bot, acc):
    try:
        return bot.worker.worker_for_account(acc)
    except Exception:  # noqa: BLE001
        return None


def _wtag(w) -> str:
    try:
        return str(w["tag"]) if w else "local"
    except Exception:  # noqa: BLE001
        return "local"


def _is_remote(bot, w) -> bool:
    try:
        return bool(w) and not bot.worker.is_local(w)
    except Exception:  # noqa: BLE001
        return False


# --------------------------------------------------------------------------- #
# start
# --------------------------------------------------------------------------- #
def validate(prefix, quota: int, accounts: int):
    """("", "") when the job may start, else (what, reason) for the refusal
    card. Checked BEFORE a single probe is spent (scenarios 17-20)."""
    if not accounts:
        return "no account selected", "pick at least one account"
    err = fc.prefix_error(prefix)
    if err:
        return "bad prefix", err
    try:
        q = int(quota)
    except (TypeError, ValueError):
        q = 0
    if q <= 0:
        return "bad quota", "the quota must be 1 or more"
    err = fc.feasible(fc.suffix_width(prefix), q, accounts)
    if err:
        return "impossible job", err
    return "", ""


async def start_job(bot, owner_id: int, accounts: list, prefix: str,
                    quota: int, mode: str, content: str):
    """Create the job and launch it. Returns the job id, or None when refused
    (a refusal always posts a card — it is never a silent no-op)."""
    what, reason = validate(prefix, quota, len(accounts or []))
    if what:
        await _safe_log(bot, fl.card_impossible(
            prefix=prefix or "—", quota=quota, reason=reason, clock=bot.now()))
        return None

    width, a, offset = fc.affine_params(prefix)
    rows = []
    for acc in accounts:
        rows.append({"id": acc["id"], "phone": acc["phone"],
                     "worker_tag": _wtag(_worker_of(bot, acc))})
    job_id = fdb.create_job(owner_id, prefix, int(quota), width, a, offset,
                            mode, content, rows)
    ctl = _ctl(job_id)
    ctl["owner_id"] = owner_id
    ctl["started"] = time.time()
    asyncio.create_task(run_job(bot, job_id))
    return job_id


async def run_job(bot, job_id: int, *, resume: bool = False):
    """Run every selected account concurrently, then report.

    One account's failure never touches the others: each leg is awaited with
    return_exceptions=True and any escape is reported as a card.
    """
    job = fdb.get_job(job_id)
    if not job:
        return
    ctl = _ctl(job_id)
    accounts = []
    for row in fdb.list_accounts(job_id):
        acc = None
        try:
            acc = bot.db.get_account(row["account_id"])
        except Exception:  # noqa: BLE001
            acc = None
        if acc:
            accounts.append(dict(acc))
        else:
            fdb.set_account_status(job_id, row["account_id"], fdb.A_SHOT,
                                   "account row is gone")
    if not accounts:
        fdb.set_status(job_id, fdb.S_DONE)
        await _safe_log(bot, fl.card_error(
            phone="—", stage="start", what="no usable account in this job",
            action="add or re-login an account, then start again",
            clock=bot.now()))
        return

    await _safe_log(bot, fl.card_stage_note(
        phone=f"{len(accounts)} account(s)", title="JOB STARTED",
        rows=[f"• Job     : #{job_id}",
              f"• Prefix  : {job['prefix']}",
              f"• Quota   : {job['quota']} fresh PER ACCOUNT",
              f"• Mode    : {'Plain text' if job['mode'] == 'text' else 'Marker forward'}",
              ("• Resumed after a restart" if resume else "• Fresh start")],
        clock=bot.now()))

    painter = asyncio.create_task(_paint_loop(bot, job_id, accounts))
    try:
        await asyncio.gather(
            *[_run_account(bot, job_id, acc) for acc in accounts],
            return_exceptions=True)
    finally:
        ctl["stop"] = True            # stop the painter
        try:
            await painter
        except Exception:  # noqa: BLE001
            pass

    fdb.set_status(job_id, fdb.S_STOPPED if is_stopped(job_id) else fdb.S_DONE)
    await _paint(bot, job_id, accounts, finished=True)
    await _report(bot, job_id, accounts)
    JOBS.pop(int(job_id), None)


# --------------------------------------------------------------------------- #
# one account: MINE + VERIFY concurrently, then SEND
# --------------------------------------------------------------------------- #
async def _run_account(bot, job_id: int, acc: dict):
    aid = int(acc["id"])
    phone = acc["phone"]
    w = _worker_of(bot, acc)
    wtag = _wtag(w)
    job = fdb.get_job(job_id)
    quota = int(job["quota"])

    await _safe_log(bot, fl.card_stage_note(
        phone=phone, worker_tag=wtag, title="ACCOUNT STARTED",
        rows=[f"• Quota      : {quota} fresh contacts",
              f"• Probe speed: {_probe_delay(bot)}s",
              f"• Batch      : {fc.VERIFY_BATCH} contacts per scan",
              f"• Settle     : {fc.SETTLE_SEC}s before a contact is scanned"],
        clock=bot.now()))

    state = {"mining_done": False, "mining_paused": False, "fatal": None}
    try:
        # MINE and VERIFY run together: mining never waits for a scan.
        await asyncio.gather(
            _mine_loop(bot, job_id, acc, w, state),
            _verify_loop(bot, job_id, acc, w, state),
        )
    except Exception as e:  # noqa: BLE001
        await _safe_log(bot, fl.card_error(
            phone=phone, worker_tag=wtag, stage="mine/verify",
            what="the account's pipeline stopped unexpectedly",
            detail=repr(e)[:260],
            action="the other accounts keep going; check the log above",
            clock=bot.now()))

    if state["fatal"]:
        return                         # the card was already posted

    fresh = fdb.fresh_count(job_id, aid)
    met = fc.quota_met(fresh, quota)
    fdb.set_account_status(job_id, aid,
                           fdb.A_QUOTA_MET if met else fdb.A_SHORT,
                           "" if met else "number space exhausted")
    counts = fdb.grade_counts(job_id, aid)
    await _safe_log(bot, fl.card_stage_note(
        phone=phone, worker_tag=wtag,
        title="QUOTA MET" if met else "ENDED SHORT",
        rows=[f"• Fresh   : {fresh}/{quota}",
              f"• Grades  : online {counts[fc.G_ONLINE]} · "
              f"today {counts[fc.G_TODAY]} · recently {counts[fc.G_RECENT]}",
              f"• Built   : {counts[fc.G_STALE] + fresh + counts[fc.G_UNKNOWN]}"
              f"  (stale {counts[fc.G_STALE]}, unknown {counts[fc.G_UNKNOWN]})"]
             + ([] if met else
                ["• The prefix ran out of unprobed numbers.",
                 "• Sending what was found (your choice)."]),
        clock=bot.now()))

    if is_stopped(job_id):
        return
    # decision 1: this account sends NOW, without waiting for the others.
    await _send_phase(bot, job_id, acc, w)


def _probe_delay(bot) -> float:
    """Seconds between probes. Fresh Miner uses its OWN delay (default 0.5s,
    fast — the owner has no add-rate limit) stored in the generic app_settings
    k/v so it is tunable without touching the pinned core db schema and without
    slowing down Discovery / Pool Brain, which keep their own setting."""
    try:
        return max(0.0, float(bot.db.get_float_setting("fm_probe_delay", 0.5)))
    except Exception:  # noqa: BLE001
        return 0.5


# --------------------------------------------------------------------------- #
# MINE
# --------------------------------------------------------------------------- #
async def _mine_loop(bot, job_id: int, acc: dict, w, state: dict):
    aid = int(acc["id"])
    phone = acc["phone"]
    wtag = _wtag(w)
    job = fdb.get_job(job_id)
    quota = int(job["quota"])
    delay = _probe_delay(bot)
    consecutive_err = 0
    try:
        max_err = int(bot.db.get_max_errors())
    except Exception:  # noqa: BLE001
        max_err = 5

    try:
        while not is_stopped(job_id):
            fresh = fdb.fresh_count(job_id, aid)
            pending = len(fdb.pending_guids(job_id, aid))
            # Pace mining to verification: stop leasing once there are enough
            # contacts in flight (fresh + awaiting a verdict) to cover the
            # quota. Without this the miner races millions of numbers ahead of
            # the slower verify loop and never settles.
            if not fc.should_keep_mining(fresh=fresh, pending=pending,
                                         quota=quota):
                if fc.quota_met(fresh, quota):
                    break                   # scenario 1: quota truly met
                # enough are in flight — pause mining and let verify grade the
                # partial batch (it watches this flag). Wake as soon as a
                # verdict clears the flag, or after a short cap, then re-check.
                state["mining_paused"] = True
                for _ in range(20):        # up to ~2s, but exit the moment a
                    if is_stopped(job_id):  # verdict lands (flag cleared)
                        break
                    if not state.get("mining_paused"):
                        break
                    await asyncio.sleep(0.1)
                if is_stopped(job_id):
                    break
                continue
            state["mining_paused"] = False
            blk = fdb.lease_block(job_id, fc.LEASE_BLOCK)
            if not blk:
                break                       # scenario 2: space exhausted
            start, end = blk

            # build the candidate numbers for this block, dropping anything a
            # ledger already blocked (layers 2 and 3 of the no-repeat rule)
            numbers = []
            for i in range(start, end):
                disp = fc.candidate(job["prefix"], job["suffix_width"],
                                    job["affine_a"], job["affine_offset"], i)
                norm = _norm(bot, disp)
                if fc.should_skip(norm, was_leeched=_leech_reader(bot),
                                  was_sent=_sent_reader(bot)):
                    continue
                numbers.append((disp, norm))
            if not numbers:
                continue

            try:
                results = await _probe(bot, acc, w, [d for d, _n in numbers],
                                       delay, job_id=job_id)
                consecutive_err = 0
            except _WorkerOld:
                state["fatal"] = "worker_old"
                fdb.set_account_status(job_id, aid, fdb.A_WORKER_OLD,
                                       "no per-number results")
                await _safe_log(bot, fl.card_worker_old(
                    phone=phone, worker_tag=wtag, clock=bot.now()))
                return
            except Exception as e:  # noqa: BLE001
                dead, detail = await _check_access(bot, acc, e)
                if dead:                     # scenario 3
                    state["fatal"] = "shot"
                    fdb.set_account_status(job_id, aid, fdb.A_SHOT, detail)
                    await _safe_log(bot, fl.card_shot(
                        phone=phone, worker_tag=wtag, detail=detail,
                        clock=bot.now()))
                    return
                consecutive_err += 1         # scenario 5
                await _safe_log(bot, fl.card_error(
                    phone=phone, worker_tag=wtag, stage="mine",
                    what=f"probe block [{start},{end}) failed",
                    detail=repr(e)[:240],
                    action="retrying; the block is not re-leased so no number "
                           "is probed twice",
                    clock=bot.now()))
                if consecutive_err >= max_err:
                    wait = _resume_wait(bot)
                    await _safe_log(bot, fl.card_stage_note(
                        phone=phone, worker_tag=wtag, title="PAUSED",
                        rows=[f"• {max_err} errors in a row",
                              f"• waiting {wait}s then continuing"],
                        clock=bot.now()))
                    if await _sleep_or_stop(job_id, wait):
                        return
                    consecutive_err = 0
                continue

            fdb.bump_account(job_id, aid, probes=len(numbers))
            new = 0
            for r in results:
                norm = _norm(bot, r.get("phone"))
                _mark_leeched(bot, norm, bool(r.get("on_rubika")))
                if r.get("on_rubika") and r.get("guid"):
                    if fdb.add_contact(job_id, aid, norm, r["guid"]):
                        new += 1
            if new:
                fdb.bump_account(job_id, aid, mined=new)
            _ctl(job_id)["dirty"] = True
    finally:
        state["mining_done"] = True


class _WorkerOld(Exception):
    """The worker is too old to report per-number results, so it would silently
    find nothing. Same guard Pool Brain uses."""


async def _probe(bot, acc, w, display_numbers, delay, *, job_id: int = 0):
    """Probe a block remotely or locally. Returns [{phone, on_rubika, guid}].

    Reuses the project's own primitives: the worker's /contacts/add (which
    already returns per-number `results`) and rb.add_contact locally.
    """
    phone = acc["phone"]
    if _is_remote(bot, w):
        res = await bot.worker.api_call(w, "POST", "/contacts/add", {
            "phone": phone, "numbers": display_numbers, "delay": delay,
            "default_first": bot.config.CONTACT_DEFAULT_FIRST}, timeout=7200)
        if not res.get("ok"):
            raise RuntimeError(res.get("error", "probe failed"))
        results = res.get("results")
        if results is None:
            raise _WorkerOld("worker returns no per-number results")
        return results

    # LOCAL: go through account_conn, NOT a raw client. The master runs this
    # account's ONE warm connection under a per-account lock; mining and
    # verifying run concurrently, so two raw clients to the same phone would be
    # open at once — "the #1 cause of INVALID_AUTH" per account_conn. The lock
    # serialises them on the single warm connection, exactly like Pool Brain's
    # _pool_probe_block local branch.
    import account_conn
    rb = bot.rb

    async def _do(client):
        out = []
        for disp in display_numbers:
            if job_id and is_stopped(job_id):
                break
            ph = rb.normalize_phone(disp)
            if not ph:
                continue
            try:
                r = await asyncio.wait_for(
                    rb.add_contact(client, disp, bot.config.CONTACT_DEFAULT_FIRST),
                    timeout=bot.config.SEND_TIMEOUT)
                on_r = bool(r.get("on_rubika"))
                out.append({"phone": ph, "on_rubika": on_r,
                            "guid": r.get("guid") if on_r else None})
            except Exception:  # noqa: BLE001 - one bad number is not a failure
                out.append({"phone": ph, "on_rubika": False, "guid": None})
            if delay:
                await asyncio.sleep(delay)
        return out

    return await account_conn.call(phone, _do, timeout=86400)


# --------------------------------------------------------------------------- #
# VERIFY
# --------------------------------------------------------------------------- #
async def _verify_loop(bot, job_id: int, acc: dict, w, state: dict):
    """Grade settled contacts in fixed batches, concurrently with mining.

    A contact is only scanned once it has had SETTLE_SEC to let Rubika fill its
    last-seen. One graded as UNKNOWN is NOT discarded — it simply stays pending
    and is picked up by a later scan (the owner's rule).
    """
    aid = int(acc["id"])
    phone = acc["phone"]
    wtag = _wtag(w)
    job = fdb.get_job(job_id)
    quota = int(job["quota"])

    while True:
        if is_stopped(job_id) or state.get("fatal"):
            return
        done_mining = bool(state.get("mining_done"))
        pending = fdb.pending_guids(job_id, aid)
        now = time.time()
        settled = [p["guid"] for p in pending
                   if now - p["built_at"] >= fc.SETTLE_SEC]

        if not fc.should_verify(unverified=len(pending), settled=len(settled),
                                mining_done=done_mining,
                                mining_paused=bool(state.get("mining_paused"))):
            if done_mining and not pending:
                return
            # nothing to grade yet — wait briefly and re-check. Short so the
            # mine/verify hand-off stays tight; the settle wait itself is what
            # paces real scans, not this poll.
            if await _sleep_or_stop(job_id, 1):
                return
            continue

        batch = settled[:fc.VERIFY_BATCH]
        try:
            grades = await _grade(bot, acc, w, batch)
        except _WorkerOld:
            state["fatal"] = "worker_old"
            fdb.set_account_status(job_id, aid, fdb.A_WORKER_OLD,
                                   "no /contacts/grade")
            await _safe_log(bot, fl.card_worker_old(
                phone=phone, worker_tag=wtag, clock=bot.now()))
            return
        except Exception as e:  # noqa: BLE001
            dead, detail = await _check_access(bot, acc, e)
            if dead:
                state["fatal"] = "shot"
                fdb.set_account_status(job_id, aid, fdb.A_SHOT, detail)
                await _safe_log(bot, fl.card_shot(
                    phone=phone, worker_tag=wtag, detail=detail,
                    clock=bot.now()))
                return
            await _safe_log(bot, fl.card_error(
                phone=phone, worker_tag=wtag, stage="verify",
                what=f"freshness scan of {len(batch)} contacts failed",
                detail=repr(e)[:240],
                action="these contacts stay pending and are re-scanned",
                clock=bot.now()))
            if await _sleep_or_stop(job_id, 10):
                return
            continue

        fdb.set_grades(job_id, aid, grades)
        fdb.bump_account(job_id, aid, scans=1)
        _ctl(job_id)["dirty"] = True
        # a verdict just landed: let the miner re-evaluate immediately instead
        # of sitting out its pause. If these graded stale the miner will need
        # to lease more; if fresh, it will stop. Either way, don't make it wait.
        state["mining_paused"] = False

        if fc.quota_met(fdb.fresh_count(job_id, aid), quota):
            return
        if done_mining and len(settled) <= len(batch):
            # everything that could settle has been graded
            if not fdb.pending_guids(job_id, aid):
                return


async def _grade(bot, acc, w, guids: list) -> dict:
    """{guid: grade} using the project's OWN send scan.

    Remote: the session lives on the worker, so the worker grades it.
    Local: grade here with the same send_order code.
    """
    if not guids:
        return {}
    phone = acc["phone"]
    if _is_remote(bot, w):
        res = await bot.worker.api_call(w, "POST", "/contacts/grade", {
            "phone": phone, "guids": guids}, timeout=1800)
        if not res.get("graded"):
            raise _WorkerOld("worker has no /contacts/grade")
        if not res.get("ok"):
            raise RuntimeError(res.get("error", "grade failed"))
        got = res.get("grades") or {}
        return {g: got.get(g, fc.G_UNKNOWN) for g in guids}

    # LOCAL: same single-warm-connection discipline as the local probe above —
    # grade on the account's warm connection under its lock, never a second
    # raw client that would race the miner's connection.
    import account_conn
    import send_order as so
    want = set(guids)

    async def _do(client):
        got = {}
        for u in await so._fetch(client, "contacts"):
            g = so._guid_of(u)
            if g and g in want:
                got[g] = fc.grade_contact(u, send_order=so)
        return got

    out = await account_conn.call(phone, _do, timeout=1800)
    for g in guids:
        out.setdefault(g, fc.G_UNKNOWN)
    return out


# --------------------------------------------------------------------------- #
# SEND
# --------------------------------------------------------------------------- #
async def _send_phase(bot, job_id: int, acc: dict, w):
    """Hand this account's own fresh contacts to the existing send engine,
    ordered hottest-first. No re-scan (decision 3)."""
    aid = int(acc["id"])
    phone = acc["phone"]
    wtag = _wtag(w)
    job = fdb.get_job(job_id)
    mode = (job.get("mode") or "text").lower()
    content = job.get("content") or ""

    rows = fdb.fresh_rows(job_id, aid, unsent_only=True)
    ordered = fc.send_order_of(rows)
    if not ordered:
        await _safe_log(bot, fl.card_error(
            phone=phone, worker_tag=wtag, stage="send",
            what="nothing to send — this account found no fresh contacts",
            detail="contacts may have been built but none was online, seen "
                   "today, or marked Recently",
            action="try a different prefix, or run at a busier time of day",
            clock=bot.now()))
        fdb.set_account_status(job_id, aid, fdb.A_DONE, "no fresh contacts")
        return

    # Resolve the content method into (send_mode, marker). THREE methods, same
    # as every other send path in the panel:
    #   text   -> run_send(mode="text"), no marker
    #   marker -> forward the global marked post
    #   file   -> the "File + Caption" method: upload the stored file into this
    #             account's Saved Messages FIRST (reusing caption_file's proven
    #             upload + worker/IP fallback), then forward it. The caption IS
    #             the marker. send_w is the node that actually holds the file.
    send_mode = "text" if mode == "text" else "marker"
    marker = None
    send_w = w
    if mode == "marker":
        marker = bot.db.get_marker()
    elif mode == "file":
        try:
            import caption_file
        except Exception as e:  # noqa: BLE001
            await _safe_log(bot, fl.card_error(
                phone=phone, worker_tag=wtag, stage="send",
                what="File + Caption is unavailable on this build",
                detail=repr(e)[:200], clock=bot.now()))
            fdb.set_account_status(job_id, aid, fdb.A_DONE, "capfile missing")
            return
        if not caption_file.has_file():
            await _safe_log(bot, fl.card_error(
                phone=phone, worker_tag=wtag, stage="send",
                what="no File + Caption is set",
                action="set it in 📌 Content → “File + Caption”, then re-run",
                clock=bot.now()))
            fdb.set_account_status(job_id, aid, fdb.A_DONE, "no file set")
            return
        info = {}
        up_ok, up_detail = await caption_file.upload_for_account(bot, acc,
                                                                out=info)
        if not up_ok:
            await _safe_log(bot, fl.card_error(
                phone=phone, worker_tag=wtag, stage="send",
                what="uploading the File + Caption failed",
                detail=str(up_detail)[:240],
                action="check the account/worker, then re-run",
                clock=bot.now()))
            fdb.set_account_status(job_id, aid, fdb.A_DONE, "upload failed")
            return
        marker = caption_file.get_caption()
        # send FROM the node that holds the just-uploaded file (the IP-fallback
        # may have put it on a worker other than this account's home one).
        send_w = info.get("worker") or w

    counts = fdb.grade_counts(job_id, aid)
    fdb.set_account_status(job_id, aid, fdb.A_SENDING)
    fdb.set_status(job_id, fdb.S_SENDING)
    _method_label = {"text": "Plain text", "marker": "Marker forward",
                     "file": "File + Caption"}.get(mode, mode)
    await _safe_log(bot, fl.card_stage_note(
        phone=phone, worker_tag=_wtag(send_w), title="SEND STARTED",
        rows=[f"• Recipients : {len(ordered)}  (hottest first)",
              f"• Order      : online {counts[fc.G_ONLINE]} · "
              f"today {counts[fc.G_TODAY]} · recently {counts[fc.G_RECENT]}",
              f"• Content    : {_method_label}"],
        clock=bot.now()))

    try:
        if _is_remote(bot, send_w):
            payload = {
                "account_id": aid, "phone": phone, "remote": True,
                "worker_id": send_w["id"], "total": len(ordered),
                "recipients": ordered, "is_resume": False,
                "mode": send_mode, "text": content,
                # the order is ALREADY the owner's freshness order; presence
                # re-ordering here would throw that away.
                "order_by_presence": False,
                "fm_job_id": job_id, "suppress_resume_panel": True, "tag": ""}
            if marker is not None:
                payload["marker"] = marker     # forward THIS post (caption/global)
            await bot.run_send_remote(_ctl(job_id).get("owner_id", 0), payload)
        else:
            saved_guid = mid = ""
            if send_mode != "text":
                saved_guid, mid = await bot._find_marker_local(phone, marker)
                if not mid:
                    await _safe_log(bot, fl.card_error(
                        phone=phone, worker_tag=wtag, stage="send",
                        what="the post to forward was not found in Saved Messages",
                        detail=(f"looked up by caption «{marker[:40]}»"
                                if mode == "file" else "global marker"),
                        action=("re-run (the file re-uploads)" if mode == "file"
                                else "mark the post again, or use plain text"),
                        clock=bot.now()))
                    fdb.set_account_status(job_id, aid, fdb.A_DONE,
                                           "marker missing")
                    return
            payload = {
                "account_id": aid, "phone": phone, "saved_guid": saved_guid,
                "mid": mid, "recipients": ordered, "mode": send_mode,
                "text": content, "fm_job_id": job_id,
                "suppress_resume_panel": True, "tag": ""}
            if marker is not None:
                payload["marker"] = marker
            await bot.run_send(_ctl(job_id).get("owner_id", 0), payload)
    except Exception as e:  # noqa: BLE001
        await _safe_log(bot, fl.card_error(
            phone=phone, worker_tag=wtag, stage="send",
            what="the send leg failed", detail=repr(e)[:240],
            action="unsent contacts are kept and come back on the next run",
            clock=bot.now()))

    fdb.set_account_status(job_id, aid, fdb.A_DONE)
    _ctl(job_id)["dirty"] = True


# --------------------------------------------------------------------------- #
# cards
# --------------------------------------------------------------------------- #
def _rows_for_card(bot, job_id: int, accounts: list) -> list:
    out = []
    for acc in accounts:
        aid = int(acc["id"])
        rec = next((r for r in fdb.list_accounts(job_id)
                    if int(r["account_id"]) == aid), None) or {}
        total_fresh = fdb.fresh_count(job_id, aid)
        queued = len(fdb.fresh_rows(job_id, aid, unsent_only=False)) \
            if rec.get("status") in (fdb.A_SENDING, fdb.A_DONE) else 0
        out.append({
            "phone": acc.get("phone", "?"),
            "worker_tag": rec.get("worker_tag") or "",
            "status": rec.get("status") or fdb.A_ACTIVE,
            "fresh": total_fresh,
            "mined": rec.get("mined") or 0,
            "probes": rec.get("probes") or 0,
            "sent": fdb.sent_count(job_id, aid),
            "queued": queued,
        })
    return out


async def _paint(bot, job_id: int, accounts: list, *, finished=False) -> None:
    """Create or edit the ONE live card for this job."""
    ctl = _ctl(job_id)
    job = fdb.get_job(job_id)
    if not job:
        return
    rows = _rows_for_card(bot, job_id, accounts)
    if len(accounts) == 1:
        r = rows[0]
        counts = fdb.grade_counts(job_id, int(accounts[0]["id"]))
        body = fl.render_live(
            phone=r["phone"], worker_tag=r["worker_tag"],
            prefix=job["prefix"], target=job["quota"],
            grades={k: counts.get(k, 0) for k in fc.GRADES},
            mined=r["mined"], verified=r["mined"] - len(
                fdb.pending_guids(job_id, int(accounts[0]["id"]))),
            queued=r["queued"], sent=r["sent"],
            probes=r["probes"], scans=_scans(job_id, accounts[0]),
            batch_no=_batch_no(r["mined"]), batch_size=fc.VERIFY_BATCH,
            stage=_stage_of(r["status"], finished),
            elapsed=int(time.time() - ctl["started"]), clock=bot.now(),
            stopped=is_stopped(job_id))
    else:
        body = fl.render_fleet(
            job_id=job_id, prefix=job["prefix"], quota=job["quota"], rows=rows,
            elapsed=int(time.time() - ctl["started"]), clock=bot.now(),
            stopped=is_stopped(job_id), finished=finished)
    try:
        if ctl.get("msg_id") is None:
            m = await bot.bot.send_message(bot.config.LOG_GROUP_ID, body)
            ctl["msg_id"] = getattr(m, "id", None)
        else:
            await bot.bot.edit_message(bot.config.LOG_GROUP_ID,
                                       ctl["msg_id"], body)
    except Exception:  # noqa: BLE001 - "not modified" and friends are harmless
        pass
    ctl["dirty"] = False
    ctl["last_edit"] = time.time()


def _scans(job_id, acc) -> int:
    rec = next((r for r in fdb.list_accounts(job_id)
                if int(r["account_id"]) == int(acc["id"])), None) or {}
    return int(rec.get("scans") or 0)


def _batch_no(mined: int) -> int:
    return (max(0, int(mined)) // fc.VERIFY_BATCH) + 1


def _stage_of(status, finished) -> str:
    if finished or status in (fdb.A_DONE,):
        return fl.ST_DONE
    if status == fdb.A_SENDING:
        return fl.ST_SEND
    return fl.ST_MINE


async def _paint_loop(bot, job_id: int, accounts: list) -> None:
    """Edit the live card at a steady, throttled pace so a fast run cannot hit
    Telegram's edit rate limit."""
    await _paint(bot, job_id, accounts)
    # Wake every second so a finished/stopped job releases this task promptly,
    # but only actually edit the card every ~6s (and only when something
    # changed) to stay clear of Telegram's edit rate limit.
    tick = 0
    while not is_stopped(job_id):
        await asyncio.sleep(1)
        tick += 1
        if tick >= 6:
            tick = 0
            if _ctl(job_id).get("dirty"):
                await _paint(bot, job_id, accounts)


async def _report(bot, job_id: int, accounts: list) -> None:
    """The end-of-run COST + YIELD report — posted ONCE, per the owner's call
    that these numbers do not belong on the live card."""
    job = fdb.get_job(job_id)
    if not job:
        return
    ctl = _ctl(job_id)
    elapsed = int(time.time() - ctl["started"])
    for acc in accounts:
        aid = int(acc["id"])
        rec = next((r for r in fdb.list_accounts(job_id)
                    if int(r["account_id"]) == aid), None) or {}
        counts = fdb.grade_counts(job_id, aid)
        await _safe_log(bot, fl.render_report(
            phone=acc.get("phone", "?"), worker_tag=rec.get("worker_tag") or "",
            prefix=job["prefix"], target=job["quota"],
            grades={k: counts.get(k, 0) for k in fc.GRADES},
            mined=int(rec.get("mined") or 0),
            verified=int(rec.get("mined") or 0),
            probes=int(rec.get("probes") or 0),
            scans=int(rec.get("scans") or 0),
            batches=_batch_no(int(rec.get("mined") or 0)) - 1,
            elapsed=elapsed, clock=bot.now(),
            reason=_reason_of(rec.get("status"))))


def _reason_of(status) -> str:
    return {
        fdb.A_QUOTA_MET: "quota reached",
        fdb.A_DONE: "quota reached",
        fdb.A_SHORT: "number space exhausted before the quota",
        fdb.A_SHOT: "session shot / no access — account dropped",
        fdb.A_WORKER_OLD: "worker has old code — run Workers → Update All",
    }.get(str(status or ""), "ended")


# --------------------------------------------------------------------------- #
# small adapters over the pinned core db / rubika layer
# --------------------------------------------------------------------------- #
def _norm(bot, raw) -> str:
    try:
        return bot.rb.normalize_phone(str(raw or ""))
    except Exception:  # noqa: BLE001
        return ""


def _leech_reader(bot):
    try:
        return bot.db.was_leeched
    except Exception:  # noqa: BLE001
        return None


def _sent_reader(bot):
    try:
        return bot.db.rubika_was_sent
    except Exception:  # noqa: BLE001
        return None


def _mark_leeched(bot, norm, on_rubika) -> None:
    if not norm:
        return
    try:
        bot.db.mark_leeched(norm, bool(on_rubika))
    except Exception:  # noqa: BLE001
        pass


def _resume_wait(bot) -> int:
    try:
        return int(bot.db.get_resume_wait())
    except Exception:  # noqa: BLE001
        return 300


async def _sleep_or_stop(job_id: int, seconds) -> bool:
    """Sleep in 1-second steps so a stop is noticed quickly. True == stopped."""
    for _ in range(max(0, int(seconds))):
        if is_stopped(job_id):
            return True
        await asyncio.sleep(1)
    return is_stopped(job_id)


async def _check_access(bot, acc, exc):
    """(dead, detail) — is this account truly inaccessible, or was it a hiccup?

    Mirrors Pool Brain's `_pool_check_access`: a remote account is confirmed
    through the worker's /account/verify, a local one through
    account_conn.verify_session_dead. Anything else is transient and retried.
    """
    detail = repr(exc)[:200]
    try:
        import account_conn
        if account_conn.is_auth_error(exc):
            return True, f"auth error: {detail}"
    except Exception:  # noqa: BLE001
        pass
    w = _worker_of(bot, acc)
    try:
        if _is_remote(bot, w):
            res = await bot.worker.api_call(w, "POST", "/account/verify",
                                            {"phone": acc["phone"]},
                                            timeout=90)
            if res.get("dead"):
                return True, "worker reports the session is invalid"
        else:
            import account_conn
            if await account_conn.verify_session_dead(acc["phone"]):
                return True, "session verified dead locally"
    except Exception:  # noqa: BLE001
        pass
    return False, detail


# --------------------------------------------------------------------------- #
# restart recovery (scenarios 7, 8, 9)
# --------------------------------------------------------------------------- #
async def recover(bot) -> int:
    """Continue every job that was still running when the process stopped.

    Nothing is re-probed (the cursor is durable), ungraded contacts are simply
    re-scanned, and unsent contacts come back for the send phase.
    """
    n = 0
    try:
        jobs = fdb.list_open_jobs()
    except Exception:  # noqa: BLE001
        return 0
    for job in jobs:
        n += 1
        asyncio.create_task(run_job(bot, int(job["id"]), resume=True))
    return n
