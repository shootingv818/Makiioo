"""
📤 Live send card + server-switch cards — PURE renderers (no I/O).
===================================================================

Replaces the old "one log message every 50 recipients" noise with ONE live
message that is edited as the run progresses, in the project's card style
(`| ⚙ - #send`, 31-dash dividers). Shows which account, which worker/IP, which
phase (one-way vs two-way), progress, per-phase results and the switch budget.

Server switches are separate cards (owner asked for a log on every switch,
plus a follow-up saying whether it actually helped).
"""
from __future__ import annotations

import send_phase as sp

LINE = "-------------------------------"
TG_LIMIT = 4096

IC_ONEWAY = "🔸"
IC_TWOWAY = "🔹"
IC_DONE = "🏁"


def _bar(done: int, total: int, width: int = 10) -> str:
    total = max(0, int(total))
    done = max(0, min(int(done), total))
    filled = 0 if total <= 0 else max(0, min(width, int(round(width * done / total))))
    return "[" + "█" * filled + "░" * (width - filled) + "]"


def _elapsed(sec: int) -> str:
    sec = max(0, int(sec))
    return "%02d:%02d:%02d" % (sec // 3600, (sec % 3600) // 60, sec % 60)


def phase_label(phase: str) -> str:
    if phase == sp.PHASE_ONEWAY:
        return f"{IC_ONEWAY} ONE-WAY  (no chat yet)"
    if phase == sp.PHASE_TWOWAY:
        return f"{IC_TWOWAY} TWO-WAY  (contacts with chat)"
    return f"{IC_DONE} FINISHED"


def render_live(*, phone: str, tag: str, worker_tag: str, worker_ip: str,
                state: sp.PhaseState, elapsed: int, clock: str,
                stopped: bool = False) -> str:
    """Build the live send card from a PhaseState snapshot."""
    one = state.stats[sp.PHASE_ONEWAY]
    two = state.stats[sp.PHASE_TWOWAY]
    # Never render a 0 denominator while there IS progress: that produced the
    # nonsensical "620/0" bar. Fall back to the whole known list, then to the
    # work actually done.
    # Never report LESS than the servers have actually tallied. On a remote leg
    # live_sync_remote ASSIGNS the phase buckets from that worker's own job, so
    # after a server switch the buckets describe the LAST leg while per_worker
    # still holds every leg. Taking the larger of the two keeps this card's
    # total equal to the final card's instead of two adjacent messages
    # disagreeing. The two per-block bars below are deliberately left alone:
    # they describe the leg this card is currently on, and the Worker line says
    # which one that is.
    _w = (state.per_worker or {}).values()
    t_sent = max(state.total_sent(), sum(int(v.get("sent") or 0) for v in _w))
    t_fail = max(state.total_fail(), sum(int(v.get("fail") or 0) for v in _w))
    t_done = max(state.cursor, t_sent + t_fail)

    q_total = len(state.queue())
    if q_total <= 0:
        q_total = max(len(state.one_way) + len(state.two_way),
                      t_sent + t_fail, state.cursor)
    head = "LIVE" if not stopped else "STOPPED"

    # ---- ONE progress bar PER BLOCK, each with its own count ------------ #
    # The owner asked for exactly this: a two-way bar with its number and a
    # one-way bar with its number. A single combined bar could not show that
    # the two-way block had long finished while the card still said TWO-WAY.
    two_total = state.twoway_total
    one_total = state.oneway_total
    two_done = two["sent"] + two["fail"]
    one_done = one["sent"] + one["fail"]

    def _suffix(block: str, done: int, total: int) -> str:
        # the ACTIVE block carries the error streak (that is the number which
        # decides a server switch); a finished one says so; an untouched one
        # is waiting.
        if state.phase == block:
            return f" · streak {state.streak}/{sp.STREAK_LIMIT}"
        if total and done >= total:
            return " · done"
        if done == 0:
            return " · waiting"
        return ""

    two_line = (f"• {IC_TWOWAY} Two-way {_bar(two_done, two_total)} "
                f"{two_done}/{two_total}"
                f" · {two['sent']} ok · {two['fail']} fail"
                + _suffix(sp.PHASE_TWOWAY, two_done, two_total))
    if state.oneway_blocked:
        one_tail = f" · ⛔ stopped ({sp.STREAK_LIMIT} in a row)"
    else:
        one_tail = _suffix(sp.PHASE_ONEWAY, one_done, one_total)
    one_line = (f"• {IC_ONEWAY} One-way {_bar(one_done, one_total)} "
                f"{one_done}/{one_total}"
                f" · {one['sent']} ok · {one['fail']} fail" + one_tail)

    rows = [
        "| ⚙ - #send",
        LINE,
        f"--| {head} · {_elapsed(elapsed)} · {clock}",
        f"• Account : {phone}  {('#' + tag) if tag else ''}".rstrip(),
        f"• Worker  : {worker_tag or 'local'}"
        + (f" · {worker_ip}" if worker_ip else ""),
        f"• Stage   : {phase_label(state.phase)}",
        LINE,
        two_line,
        one_line,
        LINE,
        f"• Total    {_bar(t_done, q_total)} {t_done}/{q_total}"
        f" · {t_sent} ok · {t_fail} fail",
        f"• Server  : {state.switches}/{state.max_switches} switches",
        LINE,
        "--| 🌍 - engine : send",
    ]
    out = "\n".join(rows)
    return out[:TG_LIMIT]


def scan_card(*, phone: str, tag: str, worker_tag: str, worker_ip: str,
              recipients: int, twoway_in_list: int, pv_chats=None,
              scan: dict | None = None, full_scan: bool = True,
              clock: str) -> str:
    """The owner's CHECK card: does the two-way number the scan found match the
    two-way block this run is actually about to send?

    Posted once per run from the same place the live card sizes its two bars,
    so both numbers come from the SAME data and can be compared by eye. A value
    we were not given renders as "-", never a misleading 0 — the same
    convention the login card uses.

    `full_scan=False` means the run was handed an EXPLICIT list (a resume or a
    worker transfer keeps its frozen list), so a gap is expected and is
    labelled as such instead of being reported as a mismatch.
    """
    scan = scan or {}

    def _g(key):
        v = scan.get(key)
        return "-" if v is None else v

    n_list = max(0, int(recipients or 0))
    n_two = max(0, min(int(twoway_in_list or 0), n_list))
    n_one = n_list - n_two

    rows = [
        "| 🔍 - #send_check",
        LINE,
        "--| TWO-WAY CHECK",
        f"• Account : {phone}  {('#' + tag) if tag else ''}".rstrip(),
        f"• Worker  : {worker_tag or 'local'}"
        + (f" · {worker_ip}" if worker_ip else ""),
        LINE,
    ]

    if pv_chats is None:
        rows.append("• PV chats found    : -   (chat scan unavailable)")
    else:
        found = max(0, int(pv_chats))
        rows.append(f"• PV chats found    : {found}   <- real two-way")
        rows.append(f"• In this send list : {n_two}")
        gap = found - n_two
        if not full_scan:
            rows.append(f"• Gap               : {gap}"
                        "   (partial list — expected)")
        elif gap == 0:
            rows.append("• Gap               : 0   ✅ they match")
        else:
            rows.append(f"• Gap               : {gap}"
                        "   ⚠ some chats are NOT in the list")

    rows += [
        LINE,
        f"• Recipients  : {n_list}",
        f"• {IC_TWOWAY} Two-way  : {n_two}   -> sent FIRST",
        f"• {IC_ONEWAY} One-way  : {n_one}",
    ]

    # The breakdown only exists for a full scan (it comes from send_order's
    # stats), so it is omitted rather than faked on a resume.
    if scan:
        rows += [
            LINE,
            f"• Address book      : {_g('contacts')}",
            f"• Chats saved       : {_g('chat_saved')}",
            f"• Chats NOT saved   : {_g('chat_only')}   <- newly included",
        ]
        if scan.get("self_unknown"):
            rows.append("• ⚠ Own guid        : unresolved -> not-saved "
                        "chats skipped")
        if scan.get("excluded"):
            rows.append(f"• Dropped           : {_g('excluded')}"
                        "   (deleted / suspended)")

    rows += [LINE, f"🕒 {clock}", "--| 🌍 - engine : send"]
    return "\n".join(rows)[:TG_LIMIT]


def switch_card(*, n: int, total: int, phone: str, reason: str,
                from_tag: str, from_ip: str, to_tag: str, to_ip: str,
                resume_at: int, clock: str) -> str:
    return "\n".join([
        "| 🔄 - #server_switch",
        LINE,
        f"--| SWITCH {n}/{total}",
        f"• Account : {phone}",
        f"• Reason  : {reason}",
        f"• From    : {from_tag or 'local'}" + (f" · {from_ip}" if from_ip else ""),
        f"• To      : {to_tag or 'local'}" + (f" · {to_ip}" if to_ip else ""),
        f"• Resume  : from #{resume_at} (no re-send)",
        LINE,
        f"🕒 {clock}",
    ])


def switch_result_card(*, n: int, total: int, phone: str, worker_tag: str,
                       worker_ip: str, ok_after: int, fail_after: int,
                       clock: str) -> str:
    verdict = sp.switch_verdict(ok_after, fail_after)
    good = ok_after > 0 and fail_after == 0
    return "\n".join([
        f"| {'✅' if good else '⚠'} - #server_switch",
        LINE,
        f"--| SWITCH {n}/{total} — {'WORKING' if good else 'NO LUCK'}",
        f"• Account : {phone}",
        f"• Worker  : {worker_tag or 'local'}"
        + (f" · {worker_ip}" if worker_ip else ""),
        f"• First sends after switch : {ok_after} ok · {fail_after} fail",
        f"• Verdict : {verdict}",
        LINE,
        f"🕒 {clock}",
    ])


def switch_failed_card(*, n: int, total: int, phone: str, error: str,
                       clock: str) -> str:
    """The transfer itself could not be done (no spare worker / import failed).
    The run continues on the current server; the next switch is still allowed."""
    return "\n".join([
        "| ⚠ - #server_switch",
        LINE,
        f"--| SWITCH {n}/{total} — TRANSFER FAILED",
        f"• Account : {phone}",
        f"• Error   : {str(error)[:160]}",
        "• Action  : staying on the current server",
        LINE,
        f"🕒 {clock}",
    ])


def final_card(*, phone: str, state: sp.PhaseState, elapsed: int,
               clock: str) -> str:
    """End-of-run summary for the WHOLE run, including every server switch.

    The headline total is the SUM OF THE SERVERS, not the phase buckets. Why:
    on a remote leg `live_sync_remote` ASSIGNS the phase buckets from that
    worker's own job status, so after a switch those buckets hold the LAST
    leg's numbers only. `per_worker` does not have that problem — a switch
    always moves to an UNTRIED server, so each leg tallies under its own tag
    and the per-server numbers accumulate across the run. Adding them up is
    therefore the only honest total, and it is what the owner asked for: sum
    every worker that sent.
    """
    one = state.stats[sp.PHASE_ONEWAY]
    two = state.stats[sp.PHASE_TWOWAY]
    servers = state.per_worker or {}
    w_sent = sum(int(v.get("sent") or 0) for v in servers.values())
    w_fail = sum(int(v.get("fail") or 0) for v in servers.values())
    # A single-server run has identical numbers either way; the phase buckets
    # remain the fallback when no per-server tally was ever recorded.
    t_sent = w_sent if servers else state.total_sent()
    t_fail = w_fail if servers else state.total_fail()
    rows = [
        "| 🏁 - #send_done",
        LINE,
        f"• Account : {phone}",
        f"• Ran     : {_elapsed(elapsed)}",
        f"• Sent    : {t_sent} · Fail {t_fail}",
    ]
    # The one-way / two-way split is only trustworthy while the buckets still
    # add up to the real total. After a switch they describe the last leg, so
    # say "-" instead of printing a number that contradicts the line above.
    if state.total_sent() + state.total_fail() == t_sent + t_fail:
        rows += [
            f"• One-way : {one['sent']} sent · {one['fail']} fail",
            f"• Two-way : {two['sent']} sent · {two['fail']} fail",
        ]
    else:
        rows.append("• Split   : -   (multi-server run, see per server below)")
    rows += [
        f"• Switches: {state.switches}/{state.max_switches}",
        LINE,
        f"--| per server ({len(servers)})",
    ]
    best, best_n = None, -1
    for tag, v in servers.items():
        s_ok, s_fail = int(v.get("sent") or 0), int(v.get("fail") or 0)
        rows.append(f"• {tag} : {s_ok} ok · {s_fail} fail")
        if s_ok > best_n:
            best, best_n = tag, s_ok
    if not servers:
        rows.append("• -   (no per-server tally was recorded)")
    if best and len(servers) > 1:
        rows.append(f"• Best    : {best} ({best_n} ok)")
    rows += [LINE, f"🕒 {clock}"]
    return "\n".join(rows)[:TG_LIMIT]
