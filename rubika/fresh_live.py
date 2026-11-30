"""
⛏ Fresh Miner — ONE live card (PURE renderer, no I/O).
=======================================================

Same shell as the rest of the panel (`| <emoji> - #<tag>`, 31-dash dividers,
`• Key : Value` rows, a `--| 🌍 - engine : …` footer).

What this section does: build brand-new contacts from a phone prefix, keep the
ones Rubika shows as currently active, then hand them to the send engine
hottest-first.

ONE card for the whole run — mine, verify and send live side by side, the way
the send card shows its two-way and one-way bars. The card is edited in place;
it is never replaced, and the FINISHED state is the same card's last edit.

Freshness — three grades, each contact counted ONCE in its highest grade:

    🟢 Online now   last-seen visible, inside the online window
    🌞 Seen today   last-seen visible, after local midnight
    🕓 Recently     last-seen HIDDEN, Rubika itself says "Recently"

Those map 1:1 onto send_order's ONLINE_NOW / TODAY_OPEN / RECENTLY_HIDDEN
tiers — the same scan the normal send already uses. Those tiers are mutually
exclusive by construction, so the three counts are disjoint and their sum is a
true union, never the same person twice. Anything older (seen before today,
week/month ago, unknown) does NOT count toward the target.

Why every number here is clamped
--------------------------------
The send card was wrong for a week because it was handed a block size of 0 and
happily reported 100 sends into a bucket that held 44 contacts. So every bar in
this file is clamped to its own denominator and every counter is bounded by the
stage above it:

    verified <= mined          you cannot verify what was not built
    fresh    <= verified       freshness is only known after a scan
    sent     <= queued         you cannot send to more than was handed over
    queued   <= fresh          only verified-fresh contacts are queued

`clamp_counts()` enforces that chain, and scripts/fresh_card_test.py proves it.
A caller that passes nonsense gets a card that is merely pessimistic, never a
card that lies upward.
"""
from __future__ import annotations

LINE = "-------------------------------"
TG_LIMIT = 4096

# the three counted grades, hottest first (this is also the send order)
G_ONLINE = "online"
G_TODAY = "today"
G_RECENT = "recently"
GRADES = (G_ONLINE, G_TODAY, G_RECENT)

# single-width glyphs only: "☀️" carries a variation selector and renders one
# column narrower in Telegram, which knocked the number column out of line.
GRADE_ICON = {G_ONLINE: "🟢", G_TODAY: "🌞", G_RECENT: "🕓"}
GRADE_LABEL = {G_ONLINE: "Online now", G_TODAY: "Seen today",
               G_RECENT: "Recently"}

# pipeline stage currently in the foreground (a LABEL only — mine, verify and
# send all keep running; this just says where the engine's attention is)
ST_MINE = "mine"
ST_VERIFY = "verify"
ST_WAIT = "wait"
ST_SEND = "send"
ST_DONE = "done"

# Below this many built contacts, a cost RATIO is noise rather than
# information, so the live card shows the raw count only.
MIN_COST_SAMPLE = 25

STAGE_LABEL = {
    ST_MINE: "⛏ MINING  (building contacts)",
    ST_VERIFY: "🔍 VERIFYING  (scanning the batch)",
    ST_WAIT: "⏳ SETTLING  (letting Rubika fill last-seen)",
    ST_SEND: "📤 SENDING  (hottest first)",
    ST_DONE: "🏁 FINISHED",
}


def _i(v) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def _bar(done: int, total: int, width: int = 10) -> str:
    total = max(0, _i(total))
    done = max(0, min(_i(done), total))
    filled = 0 if total <= 0 else max(0, min(width, int(round(width * done / total))))
    return "[" + "█" * filled + "░" * (width - filled) + "]"


def _elapsed(sec: int) -> str:
    sec = max(0, _i(sec))
    return "%02d:%02d:%02d" % (sec // 3600, (sec % 3600) // 60, sec % 60)


def _n(v) -> str:
    """Thousands separator: probe counts get unreadable fast."""
    return f"{_i(v):,}"


def _ratio(num, den, unit: str) -> str:
    """`x per y`, or `—` when there is nothing to divide by yet — never a
    misleading 0.0 before the first result exists."""
    num, den = _i(num), _i(den)
    if den <= 0:
        return "—"
    return f"{num / den:.1f} {unit}"


def fresh_total(grades: dict) -> int:
    """The number that counts toward the target: the UNION of the three
    grades. Each contact is filed under exactly one grade, so this is a sum of
    disjoint sets."""
    g = grades or {}
    return sum(max(0, _i(g.get(k))) for k in GRADES)


def clamp_counts(*, target=0, grades=None, mined=0, verified=0,
                 queued=0, sent=0, fail=0, probes=0, scans=0,
                 batch_size=100) -> dict:
    """Enforce the stage chain so no bar can ever over-report.

    Returns a dict of SAFE numbers for the renderer. Kept separate from
    render_live so the engine can call it too and log the same values it
    displays."""
    grades = {k: max(0, _i((grades or {}).get(k))) for k in GRADES}
    mined = max(0, _i(mined))
    verified = min(max(0, _i(verified)), mined)

    # freshness is only knowable for contacts that were actually verified
    fresh = fresh_total(grades)
    if fresh > verified:
        # scale the grades down proportionally rather than silently showing a
        # fresh count larger than the scan could have produced.
        keep = verified
        out = {}
        for k in GRADES:
            share = 0 if fresh <= 0 else grades[k] * keep // fresh
            out[k] = share
        # hand any rounding remainder to the hottest grade
        rem = keep - sum(out.values())
        if rem > 0:
            out[G_ONLINE] += rem
        grades = out
        fresh = fresh_total(grades)

    queued = min(max(0, _i(queued)), fresh)
    sent_ok = max(0, _i(sent))
    sent_fail = max(0, _i(fail))
    done = min(sent_ok + sent_fail, queued) if queued else 0
    if done < sent_ok + sent_fail:
        # keep the ratio when clamping so ok/fail stay believable
        total_try = sent_ok + sent_fail
        sent_fail = 0 if total_try <= 0 else sent_fail * done // total_try
        sent_ok = done - sent_fail

    return {
        "target": max(0, _i(target)),
        "grades": grades,
        "fresh": fresh,
        "mined": mined,
        "verified": verified,
        "pending": mined - verified,
        "queued": queued,
        "sent": sent_ok,
        "fail": sent_fail,
        "attempted": sent_ok + sent_fail,
        "probes": max(0, _i(probes)),
        "scans": max(0, _i(scans)),
        "batch_size": max(1, _i(batch_size)),
    }


def render_live(*, phone: str, worker_tag: str = "", worker_ip: str = "",
                prefix: str = "", target: int = 0, grades: dict = None,
                mined: int = 0, verified: int = 0, queued: int = 0,
                sent: int = 0, fail: int = 0, probes: int = 0, scans: int = 0,
                batch_no: int = 0, batch_size: int = 100,
                stage: str = ST_MINE, elapsed: int = 0, clock: str = "",
                paused: bool = False, stopped: bool = False) -> str:
    """The ONE card: mine, verify and send on screen together."""
    c = clamp_counts(target=target, grades=grades, mined=mined,
                     verified=verified, queued=queued, sent=sent, fail=fail,
                     probes=probes, scans=scans, batch_size=batch_size)
    g = c["grades"]
    fresh = c["fresh"]
    finished = stage == ST_DONE
    head = ("FINISHED" if finished else
            "STOPPED" if stopped else
            "PAUSED" if paused else "LIVE")
    icon = "✅" if finished and c["target"] and fresh >= c["target"] else "⛏"

    # mine bar = the batch being filled right now (the conveyor), with the
    # running total beside it. There is no honest fixed denominator for total
    # mining: the engine mines until the target is met, so inventing one would
    # be a guess on the card.
    in_batch = c["mined"] % c["batch_size"]
    if c["mined"] and in_batch == 0:
        in_batch = c["batch_size"]

    rows = [
        f"--| {head} · {_elapsed(elapsed)} · {clock}",
        f"• Account : {phone}",
        f"• Worker  : {worker_tag or 'local'}"
        + (f" · {worker_ip}" if worker_ip else ""),
        f"• Prefix  : {prefix or '—'}",
        f"• Stage   : {STAGE_LABEL.get(stage, stage)}",
        LINE,
        f"• 🎯 Target  {_bar(fresh, c['target'])} {_n(fresh)}/{_n(c['target'])}"
        "  fresh",
        LINE,
        f"• ⛏ Mine    {_bar(in_batch, c['batch_size'])} "
        f"{_n(in_batch)}/{_n(c['batch_size'])}  batch #{_i(batch_no)}"
        f"  · {_n(c['mined'])} total",
        f"• 🔍 Verify  {_bar(c['verified'], c['mined'])} "
        f"{_n(c['verified'])}/{_n(c['mined'])}"
        + (f"  · {_n(c['pending'])} settling" if c["pending"] else ""),
        f"• 📤 Send    {_bar(c['attempted'], c['queued'])} "
        f"{_n(c['attempted'])}/{_n(c['queued'])}"
        + (f"  · {_n(c['sent'])} ok · {_n(c['fail'])} fail"
           if c["attempted"] else "  · waiting for target"),
        LINE,
        "--| fresh contacts  (send order)",
    ]
    for i, k in enumerate(GRADES, start=1):
        rows.append(f"• {i}. {GRADE_ICON[k]} {GRADE_LABEL[k]:<11}: "
                    f"{_n(g[k]):>4}")
    rows += [
        LINE,
        # Live cost = the RAW counters only, plus the one ratio that settles
        # quickly. "probes per FRESH contact" is deliberately NOT here: with a
        # small sample it swings wildly (one fresh contact out of 200 probes
        # reads as "200 per fresh" and lands near 17 two scans later), so on a
        # live card it is simply a wrong number. It belongs in the end-of-run
        # report, where the sample is whole. The raw probe count stays because
        # it cannot be noisy and it is the early warning that matters: if
        # probes climb while Mine does not move, the prefix is exhausted.
        f"• ⛏ Probes : {_n(c['probes'])}"
        + (f"  · {_ratio(c['probes'], c['mined'], '/ contact')}"
           if c["mined"] >= MIN_COST_SAMPLE else ""),
        f"• 🔍 Scans  : {_n(c['scans'])}",
        LINE,
        "--| 🌍 - engine : fresh_miner",
    ]
    return (f"| {icon} - #fresh_miner\n" + LINE + "\n" + "\n".join(rows))[:TG_LIMIT]


def _pct(num, den) -> str:
    """A rate as a percentage, or `—` with nothing to divide by."""
    num, den = _i(num), _i(den)
    if den <= 0:
        return "—"
    return f"{100.0 * num / den:.1f}%"


def render_report(*, phone: str, prefix: str = "", target: int = 0,
                  grades: dict = None, mined: int = 0, verified: int = 0,
                  probes: int = 0, scans: int = 0, batches: int = 0,
                  elapsed: int = 0, clock: str = "", reason: str = "",
                  worker_tag: str = "") -> str:
    """The end-of-run COST + YIELD report, posted ONCE after the target is
    filled (or the run ends).

    Everything here needs the whole sample to mean anything, which is why it is
    not on the live card. The three rates are plain facts, not estimates, and
    they are the numbers to compare one prefix or one hour against another:

        on-Rubika rate  how many probed numbers had a Rubika account
        fresh rate      how many of those contacts were actually active
        overall         fresh contacts won per probe spent
    """
    c = clamp_counts(target=target, grades=grades, mined=mined,
                     verified=verified, probes=probes, scans=scans)
    g = c["grades"]
    fresh = c["fresh"]
    hit = c["target"] and fresh >= c["target"]

    rows = [
        f"--| {'TARGET REACHED' if hit else 'ENDED SHORT'} · {_elapsed(elapsed)}",
        f"• Account : {phone}",
        f"• Worker  : {worker_tag or 'local'}",
        f"• Prefix  : {prefix or '—'}",
        f"• Result  : {_n(fresh)}/{_n(c['target'])} fresh contacts",
        LINE,
        "--| what it cost",
        f"• Probes spent   : {_n(c['probes'])}",
        f"• Contacts built : {_n(c['mined'])}",
        f"• Scans          : {_n(c['scans'])}"
        + (f"  · {_n(batches)} batches" if batches else ""),
        f"• Per contact    : {_ratio(c['probes'], c['mined'], 'probes')}",
        f"• Per fresh      : {_ratio(c['probes'], fresh, 'probes')}",
        LINE,
        "--| yield  (compare prefixes / hours with these)",
        f"• On Rubika : {_pct(c['mined'], c['probes'])}"
        "   (of probed numbers)",
        f"• Fresh     : {_pct(fresh, c['mined'])}"
        "   (of built contacts)",
        f"• Overall   : {_pct(fresh, c['probes'])}"
        "   (fresh per probe)",
        LINE,
        "--| fresh breakdown",
    ]
    for i, k in enumerate(GRADES, start=1):
        rows.append(f"• {i}. {GRADE_ICON[k]} {GRADE_LABEL[k]:<11}: "
                    f"{_n(g[k]):>4}   {_pct(g[k], fresh)}")
    if reason:
        rows += [LINE, f"• Ended   : {reason}"]
    rows += [LINE, f"🕒 {clock}", LINE, "--| 🌍 - engine : fresh_miner"]
    return (f"| {'📊' if hit else '⚠'} - #fresh_miner_report\n"
            + LINE + "\n" + "\n".join(rows))[:TG_LIMIT]


# =========================================================================== #
# FLEET card — one row per account, ONE card for the whole job.
# =========================================================================== #
def render_fleet(*, job_id: int, prefix: str, quota: int, rows: list,
                 elapsed: int = 0, clock: str = "", stopped: bool = False,
                 finished: bool = False) -> str:
    """One live card for a multi-account run.

    `rows` is one dict per account:
        {phone, worker_tag, status, fresh, mined, probes, sent, queued}

    A per-account card would mean N cards per run; the owner asked for one. So
    each account gets a compact two-line block: its quota bar, then its cost
    and send state. Totals at the bottom come from the SAME numbers, so the
    card cannot disagree with itself.
    """
    rows = list(rows or [])
    head = ("FINISHED" if finished else "STOPPED" if stopped else "LIVE")
    t_fresh = sum(max(0, _i(r.get("fresh"))) for r in rows)
    t_mined = sum(max(0, _i(r.get("mined"))) for r in rows)
    t_probes = sum(max(0, _i(r.get("probes"))) for r in rows)
    t_sent = sum(max(0, _i(r.get("sent"))) for r in rows)
    quota = max(0, _i(quota))
    goal = quota * len(rows)

    out = [
        f"--| {head} · {_elapsed(elapsed)} · {clock}",
        f"• Job     : #{_i(job_id)}",
        f"• Prefix  : {prefix or '—'}",
        f"• Quota   : {_n(quota)} fresh contacts  PER ACCOUNT",
        f"• Accounts: {len(rows)}  (one per worker)",
        LINE,
    ]
    for r in rows:
        fresh = min(max(0, _i(r.get("fresh"))), quota) if quota else 0
        st = str(r.get("status") or "")
        mark = ACCOUNT_MARK.get(st, "•")
        out.append(f"{mark} {r.get('phone', '?')}  {r.get('worker_tag', '')}"
                   .rstrip())
        out.append(f"   {_bar(fresh, quota)} {_n(fresh)}/{_n(quota)} fresh"
                   f"  · {_n(r.get('mined'))} built"
                   f"  · {_n(r.get('probes'))} probes")
        tail = STATUS_NOTE.get(st)
        sent = max(0, _i(r.get("sent")))
        queued = max(0, _i(r.get("queued")))
        if queued:
            out.append(f"   📤 sent {_n(min(sent, queued))}/{_n(queued)}")
        elif tail:
            out.append(f"   {tail}")
    out += [
        LINE,
        f"• Fleet fresh : {_n(t_fresh)}/{_n(goal)}",
        f"• Built       : {_n(t_mined)}   · Probes {_n(t_probes)}",
        f"• Sent        : {_n(t_sent)}",
        LINE,
        "--| 🌍 - engine : fresh_miner",
    ]
    icon = "✅" if finished and goal and t_fresh >= goal else "⛏"
    return (f"| {icon} - #fresh_fleet\n" + LINE + "\n" + "\n".join(out))[:TG_LIMIT]


# per-account status marks for the fleet card
ACCOUNT_MARK = {
    "active": "⛏",
    "quota_met": "✅",
    "sending": "📤",
    "done": "🏁",
    "short": "⚠",
    "shot": "🚫",
    "worker_old": "🔧",
}

STATUS_NOTE = {
    "quota_met": "✅ quota met — sending next",
    "short": "⚠ ended short — number space ran out",
    "shot": "🚫 dropped — session shot / no access",
    "worker_old": "🔧 worker needs update",
    "done": "🏁 done",
}


# =========================================================================== #
# ERROR / DIAGNOSTIC cards.
#
# The owner's requirement: if anything breaks we must SEE it. Every failure
# path in the engine posts one of these, with the precise reason, instead of a
# silent zero. This is the lesson from the send card that reported 100 sends
# into a 44-contact bucket for a week.
# =========================================================================== #
def card_error(*, phone: str, worker_tag: str = "", stage: str = "",
               what: str = "", detail: str = "", action: str = "",
               clock: str = "") -> str:
    """A precise, actionable failure card."""
    rows = [
        f"• Account : {phone}",
        f"• Worker  : {worker_tag or 'local'}",
        f"• Stage   : {stage or '—'}",
        f"• Problem : {what or 'unknown'}",
    ]
    if detail:
        rows.append(f"• Detail  : {str(detail)[:300]}")
    if action:
        rows.append(f"• Do      : {action}")
    rows += [LINE, f"🕒 {clock}", LINE, "--| 🌍 - engine : fresh_miner"]
    return ("| ⚠ - #fresh_miner_error\n" + LINE + "\n" + "\n".join(rows))[:TG_LIMIT]


def card_worker_old(*, phone: str, worker_tag: str, clock: str = "") -> str:
    """The worker cannot grade freshness, so this account would mine forever
    and never count a single fresh contact. Say so loudly.

    Note the SECOND line of the action: a worker pulls its code from
    config.GIT_REPO_URL / GIT_BRANCH, which default to another repository and
    to `main`. If those are not pointed at this branch, Update All will keep
    installing old code and this card will keep coming back.
    """
    return card_error(
        phone=phone, worker_tag=worker_tag, stage="verify",
        what="this worker has OLD code — it cannot grade contact freshness",
        detail="its /contacts/grade is missing, so every contact would stay "
               "UNKNOWN and the quota could never be reached",
        action="Workers → Update All.  If it stays old, check GIT_BRANCH / "
               "GIT_REPO_URL in the master .env first",
        clock=clock)


def card_shot(*, phone: str, worker_tag: str, detail: str = "",
              clock: str = "") -> str:
    """A dead/limited session. The account is dropped; the others continue."""
    return card_error(
        phone=phone, worker_tag=worker_tag, stage="mine",
        what="session shot / no access — this account was dropped",
        detail=detail,
        action="re-login this account, then start a new job for it. The other "
               "accounts keep going.",
        clock=clock)


def card_impossible(*, prefix: str, quota: int, reason: str,
                    clock: str = "") -> str:
    """Refused BEFORE any probe is spent (e.g. a 10-digit prefix leaves 10
    possible numbers but 100 fresh contacts were asked for)."""
    return card_error(
        phone="—", stage="start",
        what="this job cannot succeed, so nothing was started",
        detail=f"prefix {prefix} · quota {quota} — {reason}",
        action="use a SHORTER prefix or a smaller quota",
        clock=clock)


def card_stage_note(*, phone: str, worker_tag: str = "", title: str = "",
                    rows: list = None, clock: str = "") -> str:
    """A neutral progress/diagnostic note (started, paused-and-retrying,
    quota met, ended short). Separate from the live card so the live card is
    never used as a log."""
    body = list(rows or [])
    body = [f"• Account : {phone}",
            f"• Worker  : {worker_tag or 'local'}"] + body
    body += [LINE, f"🕒 {clock}", LINE, "--| 🌍 - engine : fresh_miner"]
    return (f"| ⛏ - #fresh_miner · {title}\n" + LINE + "\n"
            + "\n".join(body))[:TG_LIMIT]
