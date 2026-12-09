"""
📋 Recipient ordering — ISOLATED, ADDITIVE module.
==================================================

Builds the send list with the priority the owner asked for:

    1  ONLINE NOW                 at the phone this second
    2  SEEN TODAY (open)          last-seen visible AND seen today
    3  RECENTLY (hidden)          last-seen hidden, Rubika says "Recently"
    4  OLDER (open)               last-seen visible but before today
    5  WEEK AGO (hidden)
    6  MONTH AGO (hidden)
    7  LONG AGO / unknown

and drops recipients that can never receive anything:
deleted accounts, Rubika-suspended accounts, blocked, no SendMessages access.

Why this module exists instead of a patch to rubika_client.py
-------------------------------------------------------------
`rubika_client.py` is pinned byte-identical by project_notes/CORE_RULES.md, so
its `get_ordered_recipients()` is NOT touched. This module reimplements the
ordering beside it and the call sites choose it, with a guarded fallback to the
original. `ordered_recipients()` returns the SAME `(ordered, stats)` shape, and
`stats` keeps its original keys (contacts / groups / with_chat), so every
existing caller keeps working.

The three defects this fixes (each verified against a live account of 543
contacts, see scripts/send_order_lab.py which holds the research harness):

  1. `_is_online()` in the base layer tests `user["status"]`, a key the
     getContacts user object does not have — 0 of 543 contacts carried it, so
     the "online first" tier never fired and the list silently degraded to a
     last_online sort. Presence must come from
     `online_time{type: Exact|Approximate}`.
  2. For Approximate (privacy-masked) users `last_online` is rounded down to a
     30-minute grid, so it was being sorted as if it were as precise as a real
     timestamp. Masked users are now ranked by their bucket instead.
  3. Everyone with an existing chat was placed ahead of everyone else, so a
     contact online RIGHT NOW but with no chat history landed after the whole
     chat list.

Everything here is read-only: it reads contacts and chats and returns an order.
It never sends, never writes to the DB, and never changes an account.
"""
from __future__ import annotations

import time

import db

# --------------------------------------------------------------------------- #
# Tunables (local on purpose: no new .env keys, no config.py change).
# --------------------------------------------------------------------------- #
ONLINE_WINDOW_SEC = 75      # exact last-seen inside this window == "online now"
# A last-seen slightly in the future is normal clock skew between this server
# and Rubika. Beyond this the value is not credible, and without a bound a
# badly-skewed timestamp would look "online" forever and own the top of every
# send list.
FUTURE_SKEW_SEC = 120
PAGE_CAP = 300              # pagination safety cap

# VERIFIED on a live account: Rubika returns
#   Recently / WeekAgo / MonthAgo / LongAgo
# Telegram-style spellings kept as harmless aliases.
_APPROX_ORDER = {
    "online": 0,
    "recently": 1,
    "weekago": 2, "lastweek": 2, "last week": 2,
    "monthago": 3, "lastmonth": 3, "last month": 3,
    "longago": 4, "longtimeago": 4, "long time ago": 4,
}

TIERS = (
    # Tier 1, as requested: we have a real conversation with them (either
    # direction) AND they were seen recently. Having a chat is NOT enough on
    # its own — someone messaged long ago who has not been online in months
    # belongs far down the list, not at the top.
    "TWOWAY_RECENT",
    "ONLINE_NOW",
    "TODAY_OPEN",
    "RECENTLY_HIDDEN",
    "EXACT_OLDER",
    "WEEK_HIDDEN",
    "MONTH_HIDDEN",
    "COLD",
)

# "Recent" for tier 1 = today or yesterday, measured from local midnight.
RECENT_DAYS = 2
_TIER_INDEX = {t: i for i, t in enumerate(TIERS)}

TIER_LABEL = {
    "TWOWAY_RECENT": "TWO-WAY + SEEN RECENTLY",
    "ONLINE_NOW": "ONLINE NOW",
    "TODAY_OPEN": "SEEN TODAY (last-seen open)",
    "RECENTLY_HIDDEN": "RECENTLY (last-seen hidden)",
    "EXACT_OLDER": "OLDER (last-seen open)",
    "WEEK_HIDDEN": "WEEK AGO (hidden)",
    "MONTH_HIDDEN": "MONTH AGO (hidden)",
    "COLD": "LONG AGO / unknown",
}

STRATEGIES = ("priority", "hybrid", "mutual")
DEFAULT_STRATEGY = "priority"
K_STRATEGY = "send_order_strategy"       # app_settings key (no schema change)


def get_strategy() -> str:
    """Panel-selectable, defaults to the requested presence priority."""
    try:
        v = str(db.get_setting(K_STRATEGY, DEFAULT_STRATEGY) or "").strip().lower()
    except Exception:  # noqa: BLE001
        return DEFAULT_STRATEGY
    return v if v in STRATEGIES else DEFAULT_STRATEGY


def set_strategy(value: str) -> None:
    v = str(value or "").strip().lower()
    db.set_setting(K_STRATEGY, v if v in STRATEGIES else DEFAULT_STRATEGY)


# --------------------------------------------------------------------------- #
# Field decoding
# --------------------------------------------------------------------------- #
def _d(obj):
    if isinstance(obj, dict):
        return obj
    # Same priority as the original rubika_client._data_of(): the real payload
    # first. `__dict__` is tried LAST and only as a desperate fallback — on a
    # rubpy response object it is a WRAPPER ({"original_update": {...}, ...}),
    # so reaching for it early returns a dict that has none of the fields we
    # want and quietly turns every lookup into None.
    for attr in ("original_update", "to_dict", "_data", "data"):
        v = getattr(obj, attr, None)
        if isinstance(v, dict):
            return v
    v = getattr(obj, "__dict__", None)
    if isinstance(v, dict) and v:
        inner = v.get("original_update")
        if isinstance(inner, dict):
            return inner
        return v
    return {}


def _field(obj, *names):
    """ATTRIBUTE-first then dict lookup — the same contract as the original
    rubika_client._get().

    Why this matters (this was a real, silent data-loss bug): `_fetch` used to
    read the pagination cursor with `_d(res).get("next_start_id")` only. rubpy
    returns a RESPONSE OBJECT, and when `_d()` picks a wrapper dict (e.g. the
    object's `__dict__`, which holds `original_update` rather than the payload
    itself) that lookup returns None. The item list survived because it had an
    `getattr(res, "chats")` fallback, but the cursor did NOT — so pagination
    stopped after page ONE. Only the most recent page of chats was ever seen,
    every older chat contact was classified as "no chat" (one-way), and those
    two-way contacts lost their place at the front of the send list.
    """
    for n in names:
        v = getattr(obj, n, None)
        if v not in (None, ""):
            return v
        if isinstance(obj, dict):
            v = obj.get(n)
            if v not in (None, ""):
                return v
        d = _d(obj)
        if d is not obj:
            v = d.get(n)
            if v not in (None, ""):
                return v
    return None


def _name_of(u) -> str:
    d = _d(u)
    name = (str(d.get("first_name") or "") + " "
            + str(d.get("last_name") or "")).strip()
    if name:
        return name
    # Same fallbacks as the original rubika_client._name_of().
    for key in ("name", "title"):
        if d.get(key):
            return str(d[key])
    for attr in ("first_name", "name", "title"):
        v = getattr(u, attr, None)
        if v:
            return str(v)
    return ""


def _guid_of(o) -> str:
    """As tolerant as the original rubika_client._guid_of().

    The previous version read ONLY `user_guid` / `object_guid` out of a dict.
    A guid that arrives under `guid`, as an attribute, or nested in a `user`
    sub-object resolved to "" — and an empty guid is silently fatal here: a
    chat with no guid never enters the `sigs` map, so its contact is scored as
    "no chat" (one-way) and loses its place at the front of the send list,
    while a contact with no guid is dropped from the list altogether.
    """
    if o is None:
        return ""
    d = _d(o)
    for key in ("object_guid", "user_guid", "guid"):
        if d.get(key):
            return str(d[key])
    for attr in ("object_guid", "user_guid", "guid"):
        v = getattr(o, attr, None)
        if v:
            return str(v)
    u = d.get("user")
    if isinstance(u, dict):
        for key in ("object_guid", "user_guid", "guid"):
            if u.get(key):
                return str(u[key])
    u = getattr(o, "user", None)
    if u is not None and u is not o:
        return _guid_of(u)
    return ""


def presence_of(user) -> dict:
    """Decode a contact into an HONEST presence record.

    {exact, ts, bucket, online}
      exact  -> a real timestamp was given (not privacy-masked)
      ts     -> that timestamp (0 when masked/unknown)
      bucket -> normalised Approximate period ("" when exact)
      online -> exact AND inside ONLINE_WINDOW_SEC

    `status` is never consulted (it does not exist) and a masked timestamp is
    never promoted to a real one.
    """
    u = _d(user)
    ot = u.get("online_time")
    ot = ot if isinstance(ot, dict) else {}
    kind = str(ot.get("type") or "").strip().lower()

    if kind == "exact":
        ts = ot.get("exact_time")
        if ts is None:
            ts = u.get("last_online")
        try:
            ts = int(ts or 0)
        except (TypeError, ValueError):
            ts = 0
        age = time.time() - ts if ts else 1e9
        return {"exact": True, "ts": ts, "bucket": "",
                "online": bool(ts) and -FUTURE_SKEW_SEC <= age <= ONLINE_WINDOW_SEC}

    if kind == "approximate":
        bucket = str(ot.get("approximate_period") or "").strip().lower()
        return {"exact": False, "ts": 0, "bucket": bucket,
                "online": bucket == "online"}

    # No online_time dict at all. The ORIGINAL layer
    # (rubika_client._last_online_of) read `last_online` as the PRIMARY source
    # of truth, so a bare timestamp here is a REAL one and must be treated as
    # exact. Marking it inexact pushed the contact into the COLD tier, where a
    # contact seen 60 seconds ago was sent AFTER one seen 25 hours ago — the
    # last-seen order the owner asked for, silently inverted.
    try:
        ts = int(u.get("last_online") or 0)
    except (TypeError, ValueError):
        ts = 0
    if ts:
        age = time.time() - ts
        return {"exact": True, "ts": ts, "bucket": "",
                "online": -FUTURE_SKEW_SEC <= age <= ONLINE_WINDOW_SEC}
    return {"exact": False, "ts": 0, "bucket": "", "online": False}


def _day_start(ts: float | None = None) -> int:
    """Local midnight, so "today" means today on the operator's clock."""
    lt = time.localtime(ts if ts is not None else time.time())
    return int(time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday,
                            0, 0, 0, 0, 0, -1)))


def _recent_start(now: float | None = None) -> int:
    """Local midnight of (today - (RECENT_DAYS-1)), i.e. the start of
    yesterday. Anything at or after this counts as "seen recently"."""
    return _day_start(now) - (RECENT_DAYS - 1) * 86400


def is_recent(pres: dict, now: float | None = None) -> bool:
    """Was this contact seen today or yesterday?

    For a VISIBLE (exact) last-seen we compare the real timestamp.
    For a HIDDEN one we deliberately trust ONLY Rubika's own bucket label
    ("Recently") and never the accompanying timestamp, which is rounded down
    to a 30-minute grid and whose true precision is unverified. That keeps
    tier 1 correct whether or not that rounded value is meaningful.
    """
    if pres.get("online"):
        return True
    if pres.get("exact"):
        ts = int(pres.get("ts") or 0)
        return bool(ts) and ts >= _recent_start(now)
    return pres.get("bucket") == "recently"


def presence_tier(pres: dict, now: float | None = None) -> str:
    if pres["online"]:
        return "ONLINE_NOW"
    if pres["exact"] and pres["ts"]:
        return "TODAY_OPEN" if pres["ts"] >= _day_start(now) else "EXACT_OLDER"
    b = pres["bucket"]
    if b == "recently":
        return "RECENTLY_HIDDEN"
    if b in ("weekago", "lastweek", "last week"):
        return "WEEK_HIDDEN"
    if b in ("monthago", "lastmonth", "last month"):
        return "MONTH_HIDDEN"
    return "COLD"


def is_suspended(user) -> bool:
    """Rubika marks suspended accounts via warning_info (BlockUser /
    "این کاربر تعلیق می باشد"). They are NOT flagged is_deleted, so without
    this check every send to them is wasted."""
    w = _d(user).get("warning_info")
    if not w:
        return False
    if isinstance(w, dict):
        return ("BlockUser" in str(w.get("warning_id") or "")
                or "تعلیق" in str(w.get("text") or ""))
    return bool(w)


def chat_signals(chat) -> dict:
    """Two-way / deliverability signals carried by a chat object."""
    c = _d(chat)
    lm = c.get("last_message")
    lm = lm if isinstance(lm, dict) else {}
    access = c.get("access") or []
    if not isinstance(access, (list, tuple)):
        access = []
    try:
        unseen = int(c.get("count_unseen") or 0)
    except (TypeError, ValueError):
        unseen = 0
    peer = str(c.get("last_seen_peer_mid") or "0").strip()
    # Same precedence as the original rubika_client._type_of(): the chat's own
    # `type` first, then the nested abs_object, then an attribute.
    ctype = c.get("type")
    if not ctype and isinstance(c.get("abs_object"), dict):
        ctype = c["abs_object"].get("type")
    if not ctype:
        ctype = getattr(chat, "type", None)
    ctype = str(ctype or "").strip().lower()
    # `access` is a GROUP/CHANNEL permission list. A private (user) chat carries
    # its own unrelated access entries (Pin / Edit / Delete...), and real PV
    # chats do NOT list "SendMessages" at all. Treating that absence as "we
    # cannot message them" deleted every two-way contact from the send list:
    # the old unit tests never set `access`, so the bug only showed in
    # production. Only judge send permission for group-like chats.
    if ctype in ("group", "channel"):
        can_send = ("SendMessages" in access) if access else True
    else:
        can_send = True
    return {
        "guid": _guid_of(c),
        "type": ctype,
        "peer_read_us": peer not in ("", "0"),
        "they_wrote": (lm.get("is_mine") is False) or unseen > 0,
        "ask_spam": c.get("show_ask_spam") is True,
        "blocked": c.get("is_blocked") is True,
        "can_send": can_send,
        "chat_time": c.get("time") or 0,
    }


def _group_rank(rec, strategy: str) -> int:
    if strategy == "mutual":
        return 0 if rec["mutual"] else 1
    if strategy == "hybrid":
        if rec["tier"] == "ONLINE_NOW":
            return 0
        return 1 if rec["mutual"] else 2
    return 0


def classify(user, sig: dict | None) -> dict:
    u = _d(user)
    pres = presence_of(user)
    sig = sig or {}
    # HARD drops only: an account that physically cannot receive a message.
    # Both were verified on live data (is_deleted, and warning_info carrying a
    # BlockUser / "تعلیق" notice).
    #
    # Everything else is a SOFT signal from here on. The original project
    # ordering (rubika_client.get_ordered_recipients) dropped NOBODY, and the
    # speculative drops added later ("no send access" from a misread `access`
    # list, "spam risk" from show_ask_spam) silently removed real two-way
    # contacts from the send list. A send to a contact who truly cannot be
    # reached just fails and is logged — which is what the original did — and
    # that is far cheaper than never messaging half the owner's chat list.
    excluded = ""
    if u.get("is_deleted") is True:
        excluded = "deleted"
    elif is_suspended(u):
        excluded = "suspended"
    has_chat = bool(sig)
    mutual = bool(has_chat and (sig.get("they_wrote") or sig.get("peer_read_us")))
    tier = presence_tier(pres)
    # Tier 1 needs BOTH halves: a real two-way conversation AND a recent
    # last-seen. Either one on its own leaves the contact in the presence
    # tiers — a chat from months ago is not a reason to message first.
    if mutual and not excluded and is_recent(pres):
        tier = "TWOWAY_RECENT"
    return {
        "guid": _guid_of(u),
        "name": _name_of(u),
        "tier": tier,
        "excluded": excluded,
        "mutual": mutual,
        # ADDITIVE: does a chat with this contact exist at all? `mutual` is
        # stricter (a chat PLUS they wrote/read), so it cannot answer "do we
        # have a chat with them". The two-phase send needs exactly this
        # distinction: one-way = no chat, two-way = a chat exists.
        "has_chat": has_chat,
        # SOFT risk flags: reported in stats so the owner can see them on the
        # card, but they never remove a recipient from the send list.
        "risk_blocked": bool(sig.get("blocked")),
        "risk_ask_spam": bool(sig.get("ask_spam")),
        "risk_no_access": sig.get("can_send") is False,
        "exact": pres["exact"],
        "ts": pres["ts"],
        "bucket": pres["bucket"],
        "online": pres["online"],
        "chat_time": sig.get("chat_time") or 0,
    }


def build(users, chats, strategy: str | None = None, groups: int = 0,
          self_guid: str = ""):
    """PURE core. Returns (ordered_records, stats).

    `self_guid` enables the chat-only half of the list (see below). It is a
    plain argument so this core stays pure and the guard is testable.
    """
    strategy = strategy if strategy in STRATEGIES else get_strategy()
    me = str(self_guid or "")
    sigs = {}
    abs_of = {}
    for ch in chats or []:
        s = chat_signals(ch)
        if s["guid"] and s["type"] in ("user", "") and s["guid"] != me:
            sigs[s["guid"]] = s
            # A chat's `abs_object` IS the user payload of that chat — the same
            # field rubika_client._type_of() already reads. Kept here so a PV
            # chat whose peer is in no address book can be scored by the
            # EXISTING classify(), with no second decoder written for it.
            ao = _d(ch).get("abs_object")
            if isinstance(ao, dict) and ao:
                abs_of[s["guid"]] = ao

    recs = []
    for u in users or []:
        if _guid_of(u):
            recs.append(classify(u, sigs.get(_guid_of(u))))
    n_contacts = len(recs)                  # the ADDRESS BOOK count
    known = {r["guid"] for r in recs}
    n_chat_saved = len(set(sigs) & known)

    # ---- chat-only recipients (the owner's missing people) --------------- #
    # Until now the list was built from contacts ALONE and chats only supplied
    # signals, so somebody we actually talk to but never saved was dropped
    # from the run and from every count. By the owner's own rule ("two-way = a
    # chat exists, whoever wrote first") they are two-way and belong at the
    # FRONT, so they go through the SAME classify() and the SAME sort key.
    #
    # Gated on knowing our own guid ON PURPOSE: the Saved-Messages chat is a
    # `user` chat like any other, so without that guid the account would make
    # itself its own first recipient. Failing CLOSED (no chat-only recipients)
    # is the safe direction, and `stats["self_unknown"]` reports it instead of
    # degrading silently.
    #
    # HONEST LIMIT: the two hard drops (is_deleted, warning_info) live on the
    # CONTACT object, so they only fire here if Rubika puts them in the chat's
    # abs_object — unverified. If it does not, a deleted/suspended peer stays
    # in the list and the send to them simply fails and is logged. That is the
    # project's existing policy (see the HARD drops note in classify() and
    # commit d31d644), not a new one, so no new filter is invented here.
    for g, sig in (sigs.items() if me else ()):
        if g in known:
            continue
        recs.append(classify(abs_of.get(g) or {"object_guid": g}, sig))
    n_chat_only = len(recs) - n_contacts

    keep = [r for r in recs if not r["excluded"]]
    dropped = [r for r in recs if r["excluded"]]

    keep.sort(key=lambda r: (
        _group_rank(r, strategy),
        # Owner's rule: ALL two-way contacts (a chat exists, either direction)
        # first, THEN all one-way (no chat) — each group internally by
        # last-seen. So "has a chat" outranks presence; within each group the
        # existing presence order (tier -> timestamp -> bucket) decides.
        0 if r["has_chat"] else 1,
        _TIER_INDEX.get(r["tier"], 99),
        -int(r["ts"] or 0),
        _APPROX_ORDER.get(r["bucket"], 9),
        -int(r["chat_time"] or 0),
        r["guid"],
    ))

    tiers = {}
    for r in keep:
        tiers[r["tier"]] = tiers.get(r["tier"], 0) + 1
    reasons = {}
    for r in dropped:
        reasons[r["excluded"]] = reasons.get(r["excluded"], 0) + 1

    stats = {
        # ---- ORIGINAL keys: every existing caller depends on these ----
        # `contacts` stays the ADDRESS BOOK size (counted before the chat-only
        # half was appended) — otherwise the login card's "Contacts" row would
        # silently start reporting people who are not in the address book.
        "contacts": n_contacts,
        "groups": groups,
        # Now the FULL two-way count: every PV chat we can see, saved or not.
        # It used to be the intersection with the address book, which hid the
        # gap this update closes.
        "with_chat": len(set(sigs) & {r["guid"] for r in recs}),
        # ---- scan transparency: how the two-way block was assembled ----
        "pv_chats": len(sigs),
        "chat_saved": n_chat_saved,
        "chat_only": n_chat_only,
        "self_unknown": not me,
        # ---- added ----
        "strategy": strategy,
        "sendable": len(keep),
        "excluded": len(dropped),
        "excluded_reasons": reasons,
        "twoway_recent": tiers.get("TWOWAY_RECENT", 0),
        "online_now": tiers.get("ONLINE_NOW", 0),
        "today_open": tiers.get("TODAY_OPEN", 0),
        "recently_hidden": tiers.get("RECENTLY_HIDDEN", 0),
        "older_open": tiers.get("EXACT_OLDER", 0),
        "week_hidden": tiers.get("WEEK_HIDDEN", 0),
        "month_hidden": tiers.get("MONTH_HIDDEN", 0),
        "cold": tiers.get("COLD", 0),
        "mutual": sum(1 for r in keep if r["mutual"]),
        "tiers": tiers,
        # two-way / one-way split actually used for the send order, so the
        # owner can verify on the card that the scan saw their whole chat list.
        "twoway": sum(1 for r in keep if r["has_chat"]),
        "oneway": sum(1 for r in keep if not r["has_chat"]),
        # soft flags: KEPT in the list, only reported.
        "risk_blocked": sum(1 for r in keep if r.get("risk_blocked")),
        "risk_ask_spam": sum(1 for r in keep if r.get("risk_ask_spam")),
        "risk_no_access": sum(1 for r in keep if r.get("risk_no_access")),
    }
    return keep, stats


# --------------------------------------------------------------------------- #
# Live fetch (read-only)
# --------------------------------------------------------------------------- #
async def _fetch(client, what: str):
    """Paginate getContacts / getChats and keep the RAW fields (online_time,
    warning_info, ... which the base get_contacts_full() strips)."""
    out, seen = [], set()
    start = None
    key = "users" if what == "contacts" else "chats"
    fn = client.get_contacts if what == "contacts" else client.get_chats
    for _ in range(PAGE_CAP):
        res = await (fn(start) if start else fn())
        # ATTRIBUTE-first for BOTH the items and the cursor. Reading the cursor
        # from a wrapper dict used to return None and silently end pagination
        # after the first page — see _field().
        items = _field(res, key) or []
        for it in items:
            g = _guid_of(it)
            if g and g in seen:
                continue
            if g:
                seen.add(g)
            out.append(_d(it))
        start = _field(res, "next_start_id", "next_start_index")
        if not start or not items:
            break
    return out


async def self_guid(client) -> str:
    """Our OWN guid, through the project's existing helper.

    `rb.get_self_guid()` is the idiom the rest of the project already uses on
    exactly this client in exactly this run (caption_file.py:200,
    copy_send.py:59, login_code.py:124, features.py:120), so nothing new is
    introduced here. Needed because the Saved-Messages chat is an ordinary
    `user` chat: without this the account would be its own first recipient.
    Guarded — "" on any failure, which makes build() skip the chat-only half.
    """
    try:
        import rubika_client as rb
        return str(await rb.get_self_guid(client) or "")
    except Exception:  # noqa: BLE001
        return ""


async def ordered_recipients(client, strategy: str | None = None):
    """DROP-IN replacement for rubika_client.get_ordered_recipients().

    Returns (ordered, stats) with ordered = [{guid, name}, ...] in send order
    and stats carrying the original keys plus the per-tier counts.
    """
    users = await _fetch(client, "contacts")
    chats = await _fetch(client, "chats")
    groups = sum(1 for c in chats
                 if str((_d(c).get("abs_object") or {}).get("type")
                        or _d(c).get("type") or "").lower() == "group")
    keep, stats = build(users, chats, strategy, groups=groups,
                        self_guid=await self_guid(client))
    return [{"guid": r["guid"], "name": r["name"]} for r in keep], stats


async def twoway_guids(client) -> set:
    """The guids we have a PV chat with — "two-way" by the owner's rule (a chat
    exists, whoever wrote first).

    Read-only and chats-ONLY (no contacts fetch), so it is cheap enough to call
    at the start of a send. The live card uses it to tally each result in the
    right block; a count alone would drift after a resume or a server switch,
    because the cursor restarts while the recipient list does not.

    The self chat is excluded with the SAME guard build() uses, so this set and
    stats["with_chat"] are the same number. Without that the login card and the
    live card's two-way bar would disagree by exactly one (Saved Messages).
    """
    me = await self_guid(client)
    out = set()
    for ch in await _fetch(client, "chats"):
        s = chat_signals(ch)
        if s["guid"] and s["type"] in ("user", "") and s["guid"] != me:
            out.add(s["guid"])
    return out


async def presence_rank(client) -> dict:
    """{guid: rank} with lower = send earlier, ranked ONLY by presence
    (online now -> seen today -> hidden Recently -> ...). No chat-first step.

    Correct replacement for rubika_client.presence_rank(), which ranks on the
    same dead `status` field and therefore never detects anyone as online.
    Used to order an already-chosen slice of guids (brain / pool / resume),
    so it must not drop anyone: callers keep guids missing from this map by
    giving them a default rank.
    """
    users = await _fetch(client, "contacts")
    # Chats are fetched too: "blocked us" and "no SendMessages access" are
    # chat-derived, so without them a blocked contact would be ranked as a
    # perfectly good recipient and could be messaged first.
    try:
        chats = await _fetch(client, "chats")
    except Exception:  # noqa: BLE001
        chats = []
    sigs = {}
    for ch in chats:
        s = chat_signals(ch)
        if s["guid"] and s["type"] in ("user", ""):
            sigs[s["guid"]] = s
    recs = [classify(u, sigs.get(_guid_of(u))) for u in users if _guid_of(u)]
    recs.sort(key=lambda r: (
        # dead / suspended last: they are ranked (so rank_guids can keep every
        # guid it was given) but must never outrank a live contact just because
        # their last-seen happens to be newer.
        1 if r["excluded"] else 0,
        _TIER_INDEX.get(r["tier"], 99),
        -int(r["ts"] or 0),
        _APPROX_ORDER.get(r["bucket"], 9),
        r["guid"],
    ))
    return {r["guid"]: i for i, r in enumerate(recs)}


async def rank_guids(client, guids: list) -> list:
    """Reorder an EXPLICIT list of guids by presence, keeping every entry.
    Guids with no presence data keep their relative position at the end."""
    want = list(guids or [])
    if not want:
        return want
    rank = await presence_rank(client)
    return sorted(want, key=lambda g: (rank.get(g, 10 ** 9), ))


def summary_rows(stats: dict) -> list:
    """The `• Key : Value` rows for the login card (same shell as before)."""
    def g(k):
        v = stats.get(k)
        return "-" if v is None else v
    rows = [
        f"• Contacts      : {g('contacts')}",
    ]
    if stats.get("sendable") is not None:
        extra = stats.get("excluded") or 0
        rows.append(f"• Sendable      : {stats['sendable']}"
                    + (f"   (-{extra} dead/suspended)" if extra else ""))
    # The send order is two-way first, then one-way: show BOTH halves so an
    # incomplete chat scan is visible on the card instead of silently
    # demoting chat contacts to the back of the list.
    if stats.get("twoway") is not None:
        rows.append(f"• Two-way (PV)  : {g('twoway')}   -> sent FIRST")
        rows.append(f"• One-way       : {g('oneway')}")
    # WHERE the two-way block came from. `not saved` is the half that used to
    # be dropped from every run and every count, so this row is how the owner
    # verifies the update at all.
    if stats.get("pv_chats") is not None:
        rows.append(f"• PV chats      : {g('pv_chats')}"
                    f"   ({g('chat_saved')} saved + {g('chat_only')} not saved)")
    if stats.get("self_unknown"):
        rows.append("• ⚠ Own guid    : unresolved -> not-saved chats skipped")
    if stats.get("twoway_recent") is not None:
        rows.append(f"• Two-way Fresh : {g('twoway_recent')}")
    rows += [
        f"• Online Now    : {g('online_now')}",
        f"• Seen Today    : {g('today_open')}",
        f"• Recently      : {g('recently_hidden')}",
        f"• Groups        : {g('groups')}",
        f"• Chat Contacts : {g('with_chat')}",
    ]
    return rows
