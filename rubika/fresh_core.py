"""
⛏ Fresh Miner — PURE logic. No I/O, no network, no DB, no bot.
===============================================================

Everything here is a plain function so every rule the owner set is provable
offline (rubpy / fastapi / .env are not available in dev). The async engine
lives in fresh_miner.py and calls into this module for every decision.

What the section does
---------------------
Build brand-new contacts from a phone prefix, keep the ones Rubika shows as
currently active, then send to them hottest-first. Two modes, same engine:

    SOLO    one account
    FLEET   several accounts, at most ONE per worker, running in parallel

The owner's rules, as decided
-----------------------------
  * Per-account QUOTA of FRESH contacts — not Pool Brain's one shared global
    target of raw Rubika hits. Every selected account must reach the quota on
    its own, and the quota number is the same for all of them.
  * A number is never probed twice (three independent layers, see below).
  * Each account gets its OWN contacts.
  * Freshness is graded ONCE, right after the batch settles. There is no
    re-scan before sending (owner's decision 3).
  * An account that cannot reach its quota sends what it has (decision 2).
  * Each account sends as soon as ITS quota is filled (decision 1).
  * The verify batch is a FIXED 100 and the settle wait is FIXED (decision 4).
  * "Fresh" uses the SAME presence window the normal send scan uses
    (decision 5) — send_order's tiers, never a second definition.
  * Stale contacts are left in the address book (decision 7).

Reused from the project, never reinvented
-----------------------------------------
  * the affine number generator and block-lease arithmetic of Pool Brain
    (bot.py `_pool_affine` / `_pool_candidate` / `_pool_lease_block`)
  * send_order's presence tiers for grading
  * db.was_leeched / rubika_was_sent as the historical anti-repeat ledgers
"""
from __future__ import annotations

import random

# --------------------------------------------------------------------------- #
# Fixed numbers (owner's decision 4: constants, not panel settings)
# --------------------------------------------------------------------------- #
VERIFY_BATCH = 100      # contacts per freshness scan
SETTLE_SEC = 60         # a new contact waits this long before it can be scanned
LEASE_BLOCK = 50        # numbers leased+probed per round — same as POOL_BLOCK
PREFIX_MIN = 2          # same guard as Pool Brain
PREFIX_MAX = 10

# --------------------------------------------------------------------------- #
# Freshness grades. These are a RENAMING of send_order's presence tiers, not a
# second opinion: one tier in, one grade out, so the two can never disagree.
# send_order assigns exactly ONE tier per contact, which is what makes the
# three grades disjoint and their sum a true union.
# --------------------------------------------------------------------------- #
G_ONLINE = "online"        # send_order ONLINE_NOW      — visible, inside window
G_TODAY = "today"          # send_order TODAY_OPEN      — visible, after midnight
G_RECENT = "recently"      # send_order RECENTLY_HIDDEN — hidden, "Recently"
GRADES = (G_ONLINE, G_TODAY, G_RECENT)

# not fresh, but still recorded so the report can show what was built
G_STALE = "stale"
G_UNKNOWN = "unknown"      # Rubika has not filled last-seen yet -> RE-SCAN later

TIER_TO_GRADE = {
    "ONLINE_NOW": G_ONLINE,
    "TWOWAY_RECENT": G_ONLINE,   # tier 1 only fires for a recently-seen contact
    "TODAY_OPEN": G_TODAY,
    "RECENTLY_HIDDEN": G_RECENT,
    "EXACT_OLDER": G_STALE,
    "WEEK_HIDDEN": G_STALE,
    "MONTH_HIDDEN": G_STALE,
    "COLD": G_STALE,
}


# --------------------------------------------------------------------------- #
# Prefix / number space
# --------------------------------------------------------------------------- #
def clean_prefix(raw) -> str | None:
    """Normalise a user-supplied prefix to a 0-leading mobile prefix.

    Same contract as bot.py `_clean_prefix` so a prefix typed into this section
    behaves exactly as it does in Discovery and Pool Brain.
    """
    digits = "".join(ch for ch in str(raw or "") if ch.isdigit())
    if not digits:
        return None
    if digits.startswith("98"):
        digits = "0" + digits[2:]
    if not digits.startswith("0"):
        digits = "0" + digits
    return digits[:11]


def prefix_error(prefix) -> str:
    """"" when the prefix is usable, otherwise the reason. Guards scenario 17."""
    if not prefix:
        return "empty prefix"
    n = len(str(prefix))
    if n < PREFIX_MIN:
        return f"too short — give at least {PREFIX_MIN} digits (e.g. 0913)"
    if n > PREFIX_MAX:
        return (f"too long — at most {PREFIX_MAX} digits, otherwise there are "
                "almost no numbers left to generate")
    return ""


def suffix_width(prefix) -> int:
    return max(0, 11 - len(str(prefix or "")))


def space_of(width) -> int:
    return 10 ** max(0, int(width))


def affine_params(prefix, rng=None):
    """(suffix_width, A, offset) for a FULL-PERIOD affine permutation over the
    suffix space 10^k — copied from Pool Brain's `_pool_affine` so both
    sections generate numbers the same proven way.

    A is forced coprime to 10^k (last digit 7 -> odd and not a multiple of 5),
    so suffix(i) = (A*i + offset) mod 10^k is a bijection. Consequence: two
    different index ranges can NEVER produce the same number, which is the
    strong half of "a number is never probed twice".

    `offset` is random per job (as in Pool Brain). That spreads jobs out but it
    does NOT stop job #2 from revisiting job #1's numbers — the historical
    ledger is what prevents that, see should_skip().
    """
    k = suffix_width(prefix)
    space = space_of(k)
    a = int(space * 0.6180339887)        # golden-ratio spread
    a -= a % 10
    a += 7                                # last digit 7 -> coprime to 10^k
    a %= space
    if a == 0:
        a = 7 % space or 7
    r = rng or random
    offset = r.randrange(space) if space > 1 else 0
    return k, a, offset


def candidate(prefix, width, affine_a, affine_offset, i: int) -> str:
    """The i-th number of this job's permutation. Same formula as
    bot.py `_pool_candidate`."""
    space = space_of(width)
    suffix = (int(affine_a) * int(i) + int(affine_offset)) % space
    return f"{prefix}{str(suffix).zfill(int(width))}"


def feasible(width, quota: int, accounts: int = 1) -> str:
    """"" when the job can possibly succeed, otherwise why not (scenario 19).

    A 10-digit prefix leaves a space of 10 numbers, so a quota of 100 is
    impossible before the first probe is ever sent. Saying so up front beats
    discovering it half an hour later. Only a FRACTION of probed numbers are on
    Rubika and only a fraction of those are fresh, so a space merely equal to
    the demand is already hopeless — the check is deliberately generous (it
    only refuses the clearly impossible) to avoid guessing a hit rate.
    """
    space = space_of(width)
    need = max(1, int(quota)) * max(1, int(accounts))
    if space < need:
        return (f"the prefix leaves only {space:,} possible numbers but "
                f"{need:,} fresh contacts are being asked for — use a SHORTER "
                "prefix or a smaller quota")
    return ""


# --------------------------------------------------------------------------- #
# Block leasing (the arithmetic half; the lock + DB half is in fresh_miner)
# --------------------------------------------------------------------------- #
def lease_range(cursor: int, width, block: int = LEASE_BLOCK):
    """(start, end) of the next index block, or None when the space is spent.

    Pure arithmetic so "no index is ever handed out twice" is testable without
    a DB: the caller persists `end` as the new cursor under a lock, exactly as
    Pool Brain's `_pool_lease_block` does.
    """
    space = space_of(width)
    cursor = max(0, int(cursor))
    if cursor >= space:
        return None
    end = min(space, cursor + max(1, int(block)))
    if end <= cursor:
        return None
    return cursor, end


def should_skip(phone_norm, *, was_leeched=None, was_sent=None) -> str:
    """"" when the number may be probed, otherwise which ledger blocked it.

    Layer 2 and 3 of the anti-repeat guarantee. Both ledgers already exist in
    the pinned core/db.py and are used as-is:
        was_leeched -> probed by an earlier job
        was_sent    -> already messaged at some point
    """
    if not phone_norm:
        return "unusable number"
    try:
        if was_sent is not None and was_sent(phone_norm):
            return "already sent before"
    except Exception:  # noqa: BLE001 - a ledger error must never block mining
        pass
    try:
        if was_leeched is not None and was_leeched(phone_norm):
            return "already probed before"
    except Exception:  # noqa: BLE001
        pass
    return ""


# --------------------------------------------------------------------------- #
# Grading
# --------------------------------------------------------------------------- #
def grade_of_tier(tier) -> str:
    """send_order tier -> Fresh Miner grade. An unknown tier is STALE, never
    silently counted as fresh."""
    return TIER_TO_GRADE.get(str(tier or "").strip().upper(), G_STALE)


def grade_contact(user, *, send_order) -> str:
    """Grade ONE raw contact object using the project's OWN send scan.

    `send_order` is injected so this stays pure and testable. The module is
    never imported here: fresh_miner passes the real one, tests pass a stub.

    A contact Rubika has not filled last-seen for yet comes back UNKNOWN rather
    than STALE, because the owner asked that those be re-scanned with the next
    batch instead of thrown away.
    """
    try:
        pres = send_order.presence_of(user)
    except Exception:  # noqa: BLE001
        return G_UNKNOWN
    if not _has_presence(pres):
        return G_UNKNOWN
    try:
        return grade_of_tier(send_order.presence_tier(pres))
    except Exception:  # noqa: BLE001
        return G_UNKNOWN


def _has_presence(pres) -> bool:
    """Did Rubika actually tell us anything about this contact's last-seen?

    No timestamp AND no bucket AND not online == nothing known yet. Treating
    that as "long ago" would permanently discard a contact that was simply
    created seconds ago, which is the case the settle wait exists for.
    """
    if not isinstance(pres, dict):
        return False
    if pres.get("online"):
        return True
    if int(pres.get("ts") or 0) > 0:
        return True
    return bool(str(pres.get("bucket") or "").strip())


def tally(grades) -> dict:
    """Count a list/iterable of grades into a dict with every key present."""
    out = {k: 0 for k in GRADES}
    out[G_STALE] = 0
    out[G_UNKNOWN] = 0
    for g in grades or ():
        key = str(g or "")
        if key in out:
            out[key] += 1
        else:
            out[G_STALE] += 1
    return out


def fresh_count(counts) -> int:
    """The number that counts toward the quota: the UNION of the three fresh
    grades. Each contact holds exactly one grade, so this is a sum of disjoint
    sets — the same person is never counted twice."""
    c = counts or {}
    return sum(max(0, int(c.get(k) or 0)) for k in GRADES)


# --------------------------------------------------------------------------- #
# Per-account decisions
# --------------------------------------------------------------------------- #
def quota_met(fresh: int, quota: int) -> bool:
    return int(fresh) >= max(1, int(quota))


def needs_more(fresh: int, quota: int) -> int:
    """How many more fresh contacts this account still owes. 0 when done."""
    return max(0, max(1, int(quota)) - max(0, int(fresh)))


# How big a buffer of still-unverified contacts to keep IN FLIGHT per unit of
# remaining need. Only a FRACTION of built contacts turn out fresh (someone
# "online now" is the minority), so pausing the miner the instant
# fresh+pending == quota makes it stall for the whole settle wait and then
# discover most of that batch was stale. Keeping several times the remaining
# need in flight keeps the miner busy during the settle wait instead of idle —
# the owner has no add-rate limit and asked for maximum speed. Over-building a
# little is fine: stale contacts just stay in the address book (decision 7).
MINE_BUFFER = 4


def should_keep_mining(*, fresh: int, pending: int, quota: int) -> bool:
    """Should the miner lease ANOTHER block?

    Mining and verifying run concurrently. The miner keeps going until the
    quota of FRESH contacts is met, but it will pause (letting verify catch up)
    once it already has a healthy BUFFER of unverified contacts in flight for
    the remaining need — so it never races millions of numbers ahead, yet never
    sits idle through the settle wait either. It resumes the moment verify
    drains that buffer below the mark and the quota is still unmet.
    """
    if quota_met(fresh, quota):
        return False
    remaining = max(1, int(quota) - max(0, int(fresh)))
    return int(pending) < remaining * MINE_BUFFER


def should_verify(*, unverified: int, settled: int, mining_done: bool,
                  batch: int = VERIFY_BATCH, mining_paused: bool = False) -> bool:
    """Is it time to run a freshness scan for this account?

    `settled` is how many of the unverified contacts are older than the settle
    wait — scanning a contact Rubika has not had time to fill is wasted work.

    A scan fires when:
      * a full batch has settled (the normal, cost-efficient case — a scan
        costs the same for 100 contacts as for 180, so we wait for a batch), OR
      * mining has FINISHED (verify the tail, never leave it ungraded), OR
      * mining has PAUSED because enough contacts are already in flight. This
        last case is essential: the miner stops feeding once fresh+pending
        covers the quota, so without it verify would wait forever for a full
        batch that will never arrive, and the job would deadlock with a pile of
        pending contacts and zero fresh.
    """
    if settled <= 0:
        return False
    if mining_done or mining_paused:
        return True
    return settled >= max(1, int(batch))


def send_order_of(rows) -> list:
    """Order an account's fresh contacts for sending: online first, then seen
    today, then Recently — the owner's order.

    `rows` are dicts with at least {guid, grade}; anything not fresh is dropped
    (a stale contact is kept in the address book but never messaged). Ties keep
    their original order so a run is reproducible.
    """
    rank = {g: i for i, g in enumerate(GRADES)}
    keep = [r for r in (rows or [])
            if isinstance(r, dict) and r.get("guid") and r.get("grade") in rank]
    return [r["guid"] for r in
            sorted(keep, key=lambda r: rank.get(r["grade"], 99))]


# --------------------------------------------------------------------------- #
# Fleet selection rule: at most ONE account per worker
# --------------------------------------------------------------------------- #
def worker_conflict(selected_worker_ids, new_worker_id) -> bool:
    """True when adding this account would put TWO accounts on one worker.

    Pool Brain's session-safety rule, kept verbatim: two sessions of different
    accounts on one worker fight over the same connection. `None` (an account
    with no worker row) is treated as its own slot and still conflicts with
    another `None`, because both would run on the master.
    """
    return new_worker_id in set(selected_worker_ids or ())
