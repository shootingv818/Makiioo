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
    eq(stats["twoway"], 1, "the page-2 chat is counted as two-way")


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
               test_wrapper_dict_does_not_blank_a_record):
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
