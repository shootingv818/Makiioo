#!/usr/bin/env python3
"""
📤 Real send-order test — the WHOLE chain, not a slice.
========================================================

The previous bug hid because tests fed split_recipients hand-made records and
never exercised the real chain `build() -> ordered_recipients() -> recipients`.
This test drives that exact chain with realistic contacts and asserts the
ACTUAL order the send loop receives.

Owner's rule (the original, restored project behaviour):
  two-way contacts (a chat exists, either direction) FIRST, ordered by most
  recent last-seen; strangers (no chat) LAST.

  python3 scripts/send_realorder_test.py --selftest
"""
import os
import sys
import time
import types

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_ROOT, "rubika"))

# send_order imports db (for the strategy setting); stub it (no .env in dev).
_db = types.ModuleType("db")
_db.get_setting = lambda k, d=None: d
_db.set_setting = lambda k, v: None
sys.modules["db"] = _db

# send_order.self_guid() asks the project's own rb.get_self_guid(). rubpy is not
# installed in dev, so the real import raises and the helper returns "" — which
# would make every chain test here pass for the WRONG reason (the chat-only half
# silently disabled). Stub the I/O boundary instead, the way the rest of the
# suite stubs rubpy, so the behaviour under test is the SERVER behaviour.
ME = "u_me"                                  # this account's own guid
_rbstub = types.ModuleType("rubika_client")


async def _stub_self_guid(client):
    return ME


_rbstub.get_self_guid = _stub_self_guid
sys.modules["rubika_client"] = _rbstub

import send_order as so  # noqa: E402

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


def _now():
    return int(time.time())


def _mk_users(specs):
    """specs: list of (guid, seconds_since_seen)."""
    n = _now()
    return [{"user_guid": g, "first_name": g,
             "online_time": {"type": "exact", "exact_time": n - age}}
            for g, age in specs]


def _mk_chat(guid, *, they_wrote=False, we_wrote=False, age=100):
    """A chat row. we_wrote -> last message is mine; they_wrote -> not mine /
    unseen. Either direction means a chat EXISTS (two-way by the owner's rule)."""
    n = _now()
    lm = {"is_mine": not they_wrote} if (they_wrote or we_wrote) else {}
    return {"object_guid": guid, "type": "user", "time": n - age,
            "last_message": lm,
            "last_seen_peer_mid": "55" if they_wrote else "0",
            "count_unseen": 1 if they_wrote else 0}


def _order(users, chats):
    """The REAL chain the send loop uses: build() then the {guid,name} list
    ordered_recipients() returns."""
    keep, _stats = so.build(users, chats)
    return [r["guid"] for r in keep]


# --------------------------------------------------------------------------- #
def test_two_way_before_strangers():
    users = _mk_users([
        ("stranger_recent", 10),      # no chat, seen 10s ago (very recent)
        ("they_wrote", 300),          # a chat, they messaged us
        ("we_wrote", 600),            # a chat, only we messaged
        ("stranger_old", 5000),       # no chat, old
    ])
    chats = [
        _mk_chat("they_wrote", they_wrote=True, age=300),
        _mk_chat("we_wrote", we_wrote=True, age=600),
    ]
    order = _order(users, chats)
    # both chat contacts must come before BOTH strangers, even though one
    # stranger was seen much more recently than either chat contact.
    i_they = order.index("they_wrote")
    i_we = order.index("we_wrote")
    i_srecent = order.index("stranger_recent")
    i_sold = order.index("stranger_old")
    ok(i_they < i_srecent and i_we < i_srecent,
       f"two-way before the recent stranger (order={order})")
    ok(max(i_they, i_we) < min(i_srecent, i_sold),
       "ALL two-way contacts come before ALL strangers")


def test_we_messaged_counts_as_two_way():
    """The owner's definition: a chat we STARTED (they never replied) is still
    two-way and must be sent before strangers. This is what broke before."""
    users = _mk_users([("we_only", 900), ("stranger", 20)])
    chats = [_mk_chat("we_only", we_wrote=True, age=900)]
    order = _order(users, chats)
    eq(order[0], "we_only",
       "a chat we started (no reply) is two-way -> sent before the stranger")


def test_two_way_sorted_by_recent_seen():
    users = _mk_users([
        ("chat_old", 9000), ("chat_mid", 4000), ("chat_new", 100)])
    chats = [_mk_chat("chat_old", they_wrote=True, age=9000),
             _mk_chat("chat_mid", they_wrote=True, age=4000),
             _mk_chat("chat_new", they_wrote=True, age=100)]
    order = _order(users, chats)
    eq(order, ["chat_new", "chat_mid", "chat_old"],
       "two-way contacts are ordered most-recently-seen first")


def test_record_carries_has_chat():
    """ordered_recipients strips to {guid,name}, but build()'s records (used by
    the live card / stats) must still expose has_chat + mutual."""
    users = _mk_users([("a", 100)])
    chats = [_mk_chat("a", they_wrote=True)]
    keep, _ = so.build(users, chats)
    rec = keep[0]
    ok("has_chat" in rec and rec["has_chat"] is True, "has_chat present on record")
    ok("mutual" in rec, "mutual still present on record")


def test_all_strangers_still_send_in_presence_order():
    """An account with NO chats at all: everyone is a stranger, ordered by
    presence — nobody is dropped, nothing is reordered away."""
    users = _mk_users([("s1", 50), ("s2", 10), ("s3", 9000)])
    order = _order(users, [])
    eq(set(order), {"s1", "s2", "s3"}, "no stranger is dropped")
    eq(order[0], "s2", "most recently seen stranger first")


# --------------------------------------------------------------------------- #
# REGRESSION: the production bug the tests above could not see.
#
# Every chat built by _mk_chat() omits `access`, so `can_send` fell into its
# "no access list -> assume True" branch and nothing was ever excluded. REAL
# Rubika PV chats DO carry an access list, and it does not contain
# "SendMessages" (that is a group/channel permission). The old code read that
# absence as "we cannot message them" and dropped the contact — so roughly
# every two-way PV vanished from the send list on the server while the suite
# stayed green.
# --------------------------------------------------------------------------- #
# Observed shape of a real private chat's access list (no "SendMessages").
_PV_ACCESS = ["Pin", "Edit", "DeleteGlobalAllMessages", "ViewMembers"]


def _mk_real_chat(guid, *, they_wrote=False, age=100, **extra):
    ch = _mk_chat(guid, they_wrote=they_wrote, we_wrote=not they_wrote, age=age)
    ch["access"] = list(_PV_ACCESS)
    ch.update(extra)
    return ch


def test_pv_access_list_does_not_drop_two_way():
    users = _mk_users([("chat_a", 400), ("chat_b", 800), ("stranger", 10)])
    chats = [_mk_real_chat("chat_a", they_wrote=True, age=400),
             _mk_real_chat("chat_b", age=800)]
    keep, stats = so.build(users, chats)
    order = [r["guid"] for r in keep]
    ok("chat_a" in order and "chat_b" in order,
       f"two-way PV contacts survive a real access list (order={order})")
    eq(stats["excluded"], 0, "a PV access list excludes nobody")
    eq(order[:2], ["chat_a", "chat_b"],
       "both two-way contacts are still sent BEFORE the recent stranger")
    eq(stats["twoway"], 2, "stats report 2 two-way contacts")
    eq(stats["oneway"], 1, "stats report 1 one-way contact")


def test_ask_spam_and_blocked_are_not_dropped():
    """show_ask_spam / is_blocked are reported, never removed — the original
    project ordering dropped nobody."""
    users = _mk_users([("spammy", 200), ("blocked", 300), ("plain", 400)])
    chats = [_mk_real_chat("spammy", they_wrote=True, age=200,
                           show_ask_spam=True),
             _mk_real_chat("blocked", they_wrote=True, age=300,
                           is_blocked=True),
             _mk_real_chat("plain", they_wrote=True, age=400)]
    keep, stats = so.build(users, chats)
    order = [r["guid"] for r in keep]
    eq(len(order), 3, "nobody is dropped for a soft risk flag")
    eq(stats["excluded"], 0, "soft flags do not count as exclusions")
    eq(stats["risk_ask_spam"], 1, "ask-spam is still REPORTED")
    eq(stats["risk_blocked"], 1, "blocked is still REPORTED")


def test_deleted_and_suspended_still_dropped():
    """The two verified hard drops must keep working."""
    n = _now()
    users = _mk_users([("good", 100)])
    users.append({"user_guid": "gone", "first_name": "gone", "is_deleted": True,
                  "online_time": {"type": "exact", "exact_time": n - 10}})
    users.append({"user_guid": "susp", "first_name": "susp",
                  "warning_info": {"warning_id": "BlockUser"},
                  "online_time": {"type": "exact", "exact_time": n - 10}})
    keep, stats = so.build(users, [])
    order = [r["guid"] for r in keep]
    eq(order, ["good"], "deleted + suspended are still excluded")
    eq(stats["excluded"], 2, "both hard drops are counted")


# --------------------------------------------------------------------------- #
# REGRESSION: chat-scan completeness. rubpy hands back a RESPONSE OBJECT; the
# cursor used to be read from a wrapper dict only, which returned None and
# ended pagination after page one. Older chats were then misread as "no chat".
# --------------------------------------------------------------------------- #
class _Resp:
    """Mimics a rubpy response object: payload reachable as ATTRIBUTES, and a
    __dict__ that is a wrapper (what _d() would latch onto)."""

    def __init__(self, key, items, next_id=None):
        self.original_update = {"wrapper": True}   # NOT the payload
        setattr(self, key, items)
        self.next_start_id = next_id


def _paged_client(users_pages, chats_pages):
    class C:
        def __init__(self):
            self.contact_calls = 0
            self.chat_calls = 0

        async def get_contacts(self, start=None):
            p = users_pages[self.contact_calls]
            self.contact_calls += 1
            nxt = "c%d" % self.contact_calls if self.contact_calls < len(users_pages) else None
            return _Resp("users", p, nxt)

        async def get_chats(self, start=None):
            p = chats_pages[self.chat_calls]
            self.chat_calls += 1
            nxt = "h%d" % self.chat_calls if self.chat_calls < len(chats_pages) else None
            return _Resp("chats", p, nxt)
    return C()


def test_chat_scan_follows_every_page():
    import asyncio
    users = _mk_users([("new_stranger", 5), ("old_chat", 9000)])
    # the chat for old_chat lives on page TWO
    pages = [[_mk_real_chat("someone_else", they_wrote=True, age=50)],
             [_mk_real_chat("old_chat", they_wrote=True, age=9000)]]
    client = _paged_client([users], pages)
    ordered, stats = asyncio.get_event_loop_policy().new_event_loop().run_until_complete(
        so.ordered_recipients(client))
    order = [r["guid"] for r in ordered]
    eq(client.chat_calls, 2, "pagination followed the cursor to page 2")
    eq(order[0], "old_chat",
       f"a chat found on page 2 is still two-way and sent first (order={order})")
    # `someone_else` is a PV chat with nobody in the address book. It is now a
    # recipient too (see the chat-only section below), so the two-way count is
    # BOTH chats, not just the contact's one. It sorts after `old_chat` because
    # a chat object carries no presence -> COLD, the tail of the two-way block.
    eq(stats["twoway"], 2, "both PV chats are counted as two-way")
    eq(stats["chat_only"], 1, "the chat with no contact is reported as such")
    ok("someone_else" in order, f"and it is in the send list ({order})")


# --------------------------------------------------------------------------- #
# REGRESSION: field-extraction parity with the ORIGINAL pinned helpers in
# rubika_client.py. send_order.py reimplemented them more narrowly, and every
# narrowing loses data silently rather than raising.
# --------------------------------------------------------------------------- #
def test_bare_last_online_is_a_real_timestamp():
    """Rubika can return a contact with last_online and NO online_time dict.
    The original layer read last_online as the primary field. Treating it as
    inexact dumped the contact in COLD, so someone seen a minute ago was sent
    after someone seen a day ago."""
    n = _now()
    fresh = {"user_guid": "bare_fresh", "first_name": "f", "last_online": n - 60}
    stale = {"user_guid": "has_ot", "first_name": "s",
             "online_time": {"type": "exact", "exact_time": n - 90000}}
    keep, _ = so.build([fresh, stale], [])
    order = [r["guid"] for r in keep]
    eq(order[0], "bare_fresh",
       "a bare last_online 60s ago outranks an online_time from 25h ago")
    p = so.presence_of(fresh)
    ok(p["exact"] is True, "a bare last_online is treated as a REAL timestamp")
    ok(so.presence_tier(p) != "COLD", "a bare last_online is not COLD")
    ok(so.is_recent(p) is True, "a bare last_online from today counts as recent")


def test_guid_shapes_all_resolve():
    """A guid under `guid`, as an attribute, or nested in `user` must resolve.
    An unresolved chat guid makes its contact look one-way."""
    eq(so._guid_of({"guid": "g1"}), "g1", "dict `guid` key resolves")
    eq(so._guid_of({"object_guid": "g2"}), "g2", "dict `object_guid` resolves")
    eq(so._guid_of({"user_guid": "g3"}), "g3", "dict `user_guid` resolves")
    eq(so._guid_of({"user": {"user_guid": "g4"}}), "g4",
       "guid nested in a `user` sub-dict resolves")

    class O:
        object_guid = "g5"
    eq(so._guid_of(O()), "g5", "guid as an ATTRIBUTE resolves")
    eq(so._guid_of(None), "", "None is safe")


def test_chat_with_guid_key_is_two_way():
    """End-to-end: a chat whose guid arrives under `guid` must still mark its
    contact two-way."""
    users = _mk_users([("gk", 5000), ("stranger", 10)])
    ch = _mk_real_chat("placeholder", they_wrote=True, age=5000)
    ch.pop("object_guid")
    ch["guid"] = "gk"
    keep, stats = so.build(users, [ch])
    order = [r["guid"] for r in keep]
    eq(order[0], "gk", f"chat found via `guid` -> two-way, sent first ({order})")
    eq(stats["twoway"], 1, "counted as two-way")


def test_chat_type_precedence_matches_original():
    """`type` wins over abs_object, like the original _type_of."""
    s = so.chat_signals({"object_guid": "x", "type": "User",
                         "abs_object": {"type": "Group"}})
    eq(s["type"], "user", "the chat's own `type` takes precedence")
    s2 = so.chat_signals({"object_guid": "y", "abs_object": {"type": "User"}})
    eq(s2["type"], "user", "abs_object.type is the fallback")


def test_wrapper_dict_does_not_blank_a_record():
    """_d() must not latch onto a response object's __dict__ wrapper."""
    class Wrapped:
        def __init__(self):
            self.original_update = {"user_guid": "real", "first_name": "R"}
    eq(so._guid_of(Wrapped()), "real", "payload read through original_update")
    eq(so._name_of(Wrapped()), "R", "name read through original_update")


# --------------------------------------------------------------------------- #
# NEW: the people we CHAT with but never SAVED.
#
# The list used to be built from getContacts ALONE — chats only ever supplied
# signals — so a real PV conversation with somebody who is not in the address
# book was dropped from the run AND from every count on the card. By the
# owner's own rule ("two-way = a chat exists, whoever wrote first") they are
# two-way contacts and belong at the FRONT of the list.
#
# build() takes `self_guid` because Saved Messages is an ordinary `user` chat:
# without it the account would message ITSELF first, on every run.
# --------------------------------------------------------------------------- #
def _mk_abs_chat(guid, *, name="", they_wrote=True, age=100, **extra):
    """A PV chat carrying the peer's own user payload in `abs_object` — the
    shape Rubika returns, and the field rubika_client._type_of() already reads.
    """
    ch = _mk_real_chat(guid, they_wrote=they_wrote, age=age, **extra)
    ao = {"object_guid": guid, "type": "User"}
    if name:
        first, _, last = name.partition(" ")
        ao["first_name"] = first
        if last:
            ao["last_name"] = last
    ch["abs_object"] = ao
    return ch


def test_unsaved_chat_enters_the_list_as_two_way():
    users = _mk_users([("saved_stranger", 5)])      # in the book, never chatted
    chats = [_mk_abs_chat("unsaved_friend", name="Reza K", they_wrote=True)]
    keep, stats = so.build(users, chats, self_guid=ME)
    order = [r["guid"] for r in keep]
    ok("unsaved_friend" in order,
       f"a chat with someone not in the address book is a recipient ({order})")
    eq(order[0], "unsaved_friend",
       "they are two-way -> sent BEFORE the stranger seen 5s ago")
    eq(stats["twoway"], 1, "counted as two-way")
    eq(stats["chat_only"], 1, "reported as a not-saved chat")
    eq(stats["contacts"], 1, "`contacts` still means the ADDRESS BOOK size")


def test_unsaved_chat_name_comes_from_abs_object():
    """A bare chat object renders a blank name (its name lives in abs_object),
    which would show up as an empty row on every card and break personalised
    text."""
    keep, _ = so.build([], [_mk_abs_chat("g_named", name="Reza K")],
                       self_guid=ME)
    eq(keep[0]["name"], "Reza K", "the peer's name is read from abs_object")


def test_self_chat_is_never_a_recipient():
    chats = [_mk_abs_chat(ME, name="Me", they_wrote=False),
             _mk_abs_chat("friend", they_wrote=True)]
    keep, stats = so.build([], chats, self_guid=ME)
    order = [r["guid"] for r in keep]
    ok(ME not in order, f"the Saved-Messages chat is excluded ({order})")
    eq(order, ["friend"], "only the real peer remains")
    eq(stats["pv_chats"], 1, "the self chat is not counted as a PV chat")
    eq(stats["chat_only"], 1, "only the friend counts as a not-saved chat")


def test_no_duplicate_when_saved_and_chatting():
    users = _mk_users([("both", 400)])
    chats = [_mk_abs_chat("both", they_wrote=True, age=400)]
    keep, stats = so.build(users, chats, self_guid=ME)
    order = [r["guid"] for r in keep]
    eq(order.count("both"), 1, "a saved contact who also has a chat appears ONCE")
    eq(stats["chat_saved"], 1, "counted as a SAVED chat")
    eq(stats["chat_only"], 0, "and NOT as a not-saved one")
    eq(stats["twoway"], 1, "counted once as two-way")


def test_scan_counts_add_up():
    users = _mk_users([("s1", 10), ("s2", 20), ("c1", 30)])
    chats = [_mk_abs_chat("c1", they_wrote=True),       # saved + chat
             _mk_abs_chat("x1", they_wrote=True),       # chat only
             _mk_abs_chat("x2", they_wrote=True)]       # chat only
    keep, stats = so.build(users, chats, self_guid=ME)
    eq(stats["contacts"], 3, "address book = 3")
    eq(stats["pv_chats"], 3, "PV chats = 3")
    eq(stats["chat_saved"], 1, "1 of those chats is with a saved contact")
    eq(stats["chat_only"], 2, "2 are with people we never saved")
    eq(stats["twoway"], 3, "two-way = every PV chat")
    eq(stats["oneway"], 2, "one-way = the 2 saved contacts with no chat")
    eq(stats["twoway"] + stats["oneway"], len(keep),
       "two-way + one-way == the whole send list")
    eq(stats["with_chat"], stats["twoway"],
       "the card's chat number IS the two-way number")
    eq(stats["sendable"], len(keep), "sendable matches the list length")


def test_unsaved_chats_sit_at_the_tail_of_the_two_way_block():
    """A chat object carries no presence, so these land in COLD — the END of
    the two-way block, never ahead of a contact we can actually rank, and still
    ahead of every stranger."""
    users = _mk_users([("chat_seen_today", 300), ("stranger", 5)])
    chats = [_mk_abs_chat("chat_seen_today", they_wrote=True, age=300),
             _mk_abs_chat("unsaved", they_wrote=True)]
    keep, _ = so.build(users, chats, self_guid=ME)
    order = [r["guid"] for r in keep]
    eq(order, ["chat_seen_today", "unsaved", "stranger"],
       "ranked two-way -> unranked two-way -> stranger")


def test_union_fails_closed_without_our_own_guid():
    """If our own guid cannot be resolved, one of those chats could BE Saved
    Messages — so no chat-only recipient is added at all, and the skip is
    REPORTED on the card instead of happening silently."""
    chats = [_mk_abs_chat("x1", they_wrote=True)]
    keep, stats = so.build(_mk_users([("c", 10)]), chats)     # no self_guid
    eq([r["guid"] for r in keep], ["c"], "no chat-only recipient is added")
    eq(stats["chat_only"], 0, "none counted")
    ok(stats["self_unknown"] is True, "and the card says so")


def test_login_number_equals_live_card_bar():
    """THE owner's reconciliation check, on the real chain.

    The live send card sizes its two-way bar with
    `sum(1 for g in recipients if g in twoway_guids(client))` (bot.py), while
    the login/check card prints `stats["twoway"]`. Two different code paths
    over the same data, so they are asserted EQUAL here — including the self
    chat, which has to be absent from both or the numbers differ by one.
    """
    import asyncio
    users = _mk_users([("s1", 10), ("c1", 30)])
    chats = [_mk_abs_chat("c1", they_wrote=True),
             _mk_abs_chat("x1", they_wrote=True),
             _mk_abs_chat(ME, they_wrote=False)]          # Saved Messages
    loop = asyncio.new_event_loop()
    try:
        ordered, stats = loop.run_until_complete(
            so.ordered_recipients(_paged_client([users], [chats])))
        tw_set = loop.run_until_complete(
            so.twoway_guids(_paged_client([users], [chats])))
    finally:
        loop.close()
    guids = [r["guid"] for r in ordered]
    bar = sum(1 for g in guids if g in tw_set)
    eq(stats["twoway"], bar, "stats['twoway'] == the live card's two-way bar")
    eq(stats["with_chat"], bar, "the card's chat number matches the bar too")
    eq(bar, 2, "and the number itself is right (c1 + x1)")
    ok(ME not in tw_set, "the self chat is out of the two-way set")
    ok(ME not in guids, "and out of the recipient list")
    eq(set(guids[:2]), {"c1", "x1"}, "both two-way contacts lead the list")


# --------------------------------------------------------------------------- #
# The CHECK card the owner reads. Pure renderer, so it is asserted directly.
# --------------------------------------------------------------------------- #
def test_check_card_reports_a_match_and_a_gap():
    sys.path.insert(0, os.path.join(_ROOT, "rubika"))
    import send_live as sl
    scan = {"contacts": 543, "pv_chats": 84, "chat_saved": 71,
            "chat_only": 13, "twoway": 84, "oneway": 472, "excluded": 5}
    good = sl.scan_card(phone="98912", tag="W4", worker_tag="w4",
                        worker_ip="1.2.3.4", recipients=556,
                        twoway_in_list=84, pv_chats=84, scan=scan,
                        clock="now")
    ok("✅ they match" in good, "a complete list reports a match")
    ok("13   <- newly included" in good, "the not-saved count is shown")
    ok("Address book      : 543" in good, "the address book row is shown")
    ok(good.startswith("| 🔍 - #send_check"), "project card shell is used")

    bad = sl.scan_card(phone="98912", tag="", worker_tag="", worker_ip="",
                       recipients=500, twoway_in_list=70, pv_chats=84,
                       scan=scan, clock="now")
    ok("Gap               : 14" in bad and "⚠" in bad,
       "a missing chat is reported as a gap, not hidden")

    part = sl.scan_card(phone="98912", tag="", worker_tag="", worker_ip="",
                        recipients=100, twoway_in_list=10, pv_chats=84,
                        scan=None, full_scan=False, clock="now")
    ok("expected" in part, "a resume's partial list is labelled, not flagged")
    ok("Address book" not in part,
       "no address-book breakdown is faked when the scan did not run")

    blind = sl.scan_card(phone="98912", tag="", worker_tag="", worker_ip="",
                         recipients=10, twoway_in_list=0, pv_chats=None,
                         scan=None, clock="now")
    ok("-   (chat scan unavailable)" in blind,
       "an unavailable scan renders '-', never a misleading 0")

    warn = sl.scan_card(phone="98912", tag="", worker_tag="", worker_ip="",
                        recipients=10, twoway_in_list=0, pv_chats=0,
                        scan={"self_unknown": True, "chat_only": 0},
                        clock="now")
    ok("Own guid" in warn, "the fail-closed case is visible on the card")


def main():
    if "--selftest" not in sys.argv:
        print("usage: send_realorder_test.py --selftest")
        return 0
    for fn in (test_two_way_before_strangers, test_we_messaged_counts_as_two_way,
               test_two_way_sorted_by_recent_seen, test_record_carries_has_chat,
               test_all_strangers_still_send_in_presence_order,
               test_pv_access_list_does_not_drop_two_way,
               test_ask_spam_and_blocked_are_not_dropped,
               test_deleted_and_suspended_still_dropped,
               test_chat_scan_follows_every_page,
               test_bare_last_online_is_a_real_timestamp,
               test_guid_shapes_all_resolve,
               test_chat_with_guid_key_is_two_way,
               test_chat_type_precedence_matches_original,
               test_wrapper_dict_does_not_blank_a_record,
               test_unsaved_chat_enters_the_list_as_two_way,
               test_unsaved_chat_name_comes_from_abs_object,
               test_self_chat_is_never_a_recipient,
               test_no_duplicate_when_saved_and_chatting,
               test_scan_counts_add_up,
               test_unsaved_chats_sit_at_the_tail_of_the_two_way_block,
               test_union_fails_closed_without_our_own_guid,
               test_login_number_equals_live_card_bar,
               test_check_card_reports_a_match_and_a_gap):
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
