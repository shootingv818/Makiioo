"""
⛏ Fresh Miner — the twenty scenarios, driven through the REAL engine.
======================================================================

Runs rubika/fresh_miner.py end to end against a fake bot, a fake worker and a
fake Rubika. rubpy / telethon / fastapi / .env do not exist in dev, so every
boundary is stubbed — but the engine, fresh_core and fresh_db under test are
the real modules.

Why this file exists: the send card lied for a week because its tests fed
hand-made records to one helper and never drove the actual chain. These tests
drive the chain.

  python3 scripts/fresh_scenario_test.py --selftest
"""
import asyncio
import os
import sys
import tempfile
import time
import types

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_ROOT, "rubika"))

# ---- stub the pinned core db BEFORE importing anything that imports it ---- #
_TMP = tempfile.mkdtemp()
_db = types.ModuleType("db")
_db.__file__ = os.path.join(_TMP, "db.py")
_LEECHED, _SENT = set(), set()
_db.was_leeched = lambda p: p in _LEECHED
_db.mark_leeched = lambda p, on: _LEECHED.add(p)
_db.rubika_was_sent = lambda p: p in _SENT
_db.rubika_mark_sent = lambda p: _SENT.add(p)
_db.get_discovery_delay = lambda: 0
_db.get_float_setting = lambda k, d=0.0: 0.0      # no real probe delay in tests
_db.get_setting = lambda k, d=None: d
_db.get_max_errors = lambda: 3
_db.get_resume_wait = lambda: 1
_db.get_marker = lambda: "MARK"
_db.get_delay = lambda: 0
sys.modules["db"] = _db

_ac = types.ModuleType("account_conn")


class _InvalidAuth(Exception):
    pass


_ac.InvalidAuthError = _InvalidAuth
_ac.is_auth_error = lambda e: isinstance(e, _InvalidAuth)


async def _vsd(_phone):
    return False


_ac.verify_session_dead = _vsd

# account_conn.call serialises work on one warm connection per phone. The stub
# tracks how many calls are IN-FLIGHT per phone so a test can prove the engine
# never opens two concurrent connections to one local account.
_ac_inflight = {}
_ac_max_inflight = {}
_ac_lock = asyncio.Lock()


async def _ac_call(phone, fn, *args, timeout=None, **kwargs):
    key = "".join(ch for ch in str(phone) if ch.isdigit())
    async with _ac_lock:
        _ac_inflight[key] = _ac_inflight.get(key, 0) + 1
        _ac_max_inflight[key] = max(_ac_max_inflight.get(key, 0),
                                    _ac_inflight[key])
    try:
        client = object()            # the warm client is opaque to callers
        return await fn(client, *args, **kwargs)
    finally:
        async with _ac_lock:
            _ac_inflight[key] -= 1


_ac.call = _ac_call
sys.modules["account_conn"] = _ac

os.environ["FRESH_DB_PATH"] = os.path.join(_TMP, "fm.db")

# caption_file is imported lazily by fresh_miner's file-mode send; stub it so
# the file method can be driven offline (no rubpy upload).
_cf = types.ModuleType("caption_file")
_cf_state = {"has": True, "caption": "MY-CAPTION", "uploaded": 0}
_cf.has_file = lambda: _cf_state["has"]
_cf.get_caption = lambda: _cf_state["caption"]


async def _cf_upload(bot, acc, out=None):
    _cf_state["uploaded"] += 1
    if out is not None:
        out["worker"] = None          # local upload (home node)
    return True, "local"


_cf.upload_for_account = _cf_upload
sys.modules["caption_file"] = _cf

import fresh_core as fc    # noqa: E402
import fresh_db as fdb     # noqa: E402
import fresh_live as fl    # noqa: E402
import fresh_miner as fm   # noqa: E402

# No real waiting in tests: a contact is scannable immediately.
fc.SETTLE_SEC = 0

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


def run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def run_full(bot, owner, accs, prefix, quota, mode, content):
    """Create a job and run it to completion inside ONE event loop.

    In production start_job() fires run_job() as a background task on the bot's
    always-running loop. A test cannot use that: a throwaway loop would close
    before the task ran. So this validates exactly as start_job does, creates
    the job row directly, and awaits run_job() inline — no second task, no DB
    lock contention. Returns the job id, or None when the job is refused.
    """
    what, reason = fm.validate(prefix, quota, len(accs or []))
    if what:
        run(fm._safe_log(bot, fl.card_impossible(
            prefix=prefix or "—", quota=quota, reason=reason, clock=bot.now())))
        return None
    width, a, offset = fc.affine_params(prefix)
    rows = [{"id": x["id"], "phone": x["phone"],
             "worker_tag": fm._wtag(bot.worker.worker_for_account(x))}
            for x in accs]
    jid = fdb.create_job(owner, prefix, int(quota), width, a, offset,
                         mode, content, rows)
    fm._ctl(jid)["owner_id"] = owner

    async def _go():
        await asyncio.wait_for(fm.run_job(bot, jid), timeout=30)
    run(_go())
    return jid


# --------------------------------------------------------------------------- #
# the fake world
# --------------------------------------------------------------------------- #
class FakeWorkerMod:
    def __init__(self, world):
        self.world = world

    def worker_for_account(self, acc):
        return self.world.workers.get(acc["phone"])

    def is_local(self, w):
        return bool(w and w.get("is_master"))

    async def api_call(self, w, method, path, payload=None, timeout=None):
        return await self.world.api(w, path, payload or {})


class World:
    """One fake Rubika + fleet. `on_rubika` decides which numbers are real and
    `grade_for` decides what the freshness scan reports."""

    def __init__(self, *, hit_every=4, grade_cycle=None, old_worker=(),
                 shoot_after=None, fail_times=0):
        self.workers = {}
        self.logs = []
        self.edits = 0
        self.sends = []
        self.hit_every = hit_every
        self.grade_cycle = grade_cycle or [fc.G_ONLINE, fc.G_TODAY,
                                           fc.G_RECENT, fc.G_STALE]
        self.old_worker = set(old_worker)
        self.shoot_after = shoot_after or {}
        self.fail_times = fail_times
        self._probe_calls = {}
        self._n = 0
        self.guid_grade = {}
        self.local_contacts = {}      # guid -> raw contact dict (local path)

    # ---- the API the engine talks to ---- #
    async def api(self, w, path, payload):
        tag = w.get("tag", "")
        phone = payload.get("phone", "")
        if path == "/account/verify":
            return {"ok": True, "dead": phone in getattr(self, "_dead", set())}
        if path == "/contacts/add":
            self._probe_calls[phone] = self._probe_calls.get(phone, 0) + 1
            limit = self.shoot_after.get(phone)
            # shoot once the probe-call count exceeds `limit` (limit 0 => the
            # very first call shoots). `is not None` so a limit of 0 is honoured
            # rather than treated as "never".
            if limit is not None and self._probe_calls[phone] > limit:
                self._dead = getattr(self, "_dead", set()) | {phone}
                raise _InvalidAuth("session invalid")
            if self.fail_times and self._probe_calls[phone] <= self.fail_times:
                raise RuntimeError("worker hiccup")
            if tag in self.old_worker:
                return {"ok": True}          # no `results` -> old worker
            return {"ok": True, "results": self._probe(payload["numbers"])}
        if path == "/contacts/grade":
            if tag in self.old_worker:
                return {"ok": True}          # no `graded` -> old worker
            return {"ok": True, "graded": True,
                    "grades": {g: self.guid_grade.get(g, fc.G_STALE)
                               for g in payload.get("guids", [])}}
        raise AssertionError(f"unexpected call {path}")

    def _probe(self, numbers):
        out = []
        for num in numbers:
            self._n += 1
            hit = (self._n % self.hit_every) == 0
            guid = f"g{self._n}" if hit else None
            if hit:
                self.guid_grade[guid] = self.grade_cycle[
                    (self._n // self.hit_every - 1) % len(self.grade_cycle)]
            out.append({"phone": num, "on_rubika": hit, "guid": guid})
        return out


class FakeBot:
    """Only what fresh_miner actually touches."""

    def __init__(self, world):
        self.world = world
        self.db = _db
        self.rb = types.SimpleNamespace(
            normalize_phone=lambda p: "".join(
                ch for ch in str(p) if ch.isdigit()) or "",
            add_contact=self._add_contact)
        self.config = types.SimpleNamespace(
            CONTACT_DEFAULT_FIRST="Friend", SEND_TIMEOUT=30, LOG_GROUP_ID=-100)
        self.worker = FakeWorkerMod(world)
        self.bot = self

    async def _add_contact(self, _client, disp, _first):
        """LOCAL probe primitive. Mirrors rubika_client.add_contact's return
        shape and records a raw contact dict so the real send_order grader can
        read presence from it."""
        self.world._n += 1
        hit = (self.world._n % self.world.hit_every) == 0
        guid = f"lg{self.world._n}" if hit else None
        if hit:
            import time as _t
            g = self.world.grade_cycle[
                (self.world._n // self.world.hit_every - 1)
                % len(self.world.grade_cycle)]
            # a raw contact object the REAL send_order.presence_of can decode
            ot = {"type": "exact", "exact_time": int(_t.time())}
            if g == fc.G_STALE:
                ot = {"type": "exact", "exact_time": int(_t.time()) - 9 * 86400}
            self.world.local_contacts[guid] = {"user_guid": guid,
                                               "online_time": ot}
        return {"on_rubika": hit, "guid": guid}

    def now(self):
        return "2026-11-29 12:00:00"

    async def log(self, text):
        self.world.logs.append(str(text))

    async def send_message(self, _chat, text):
        self.world.logs.append(str(text))
        return types.SimpleNamespace(id=4242)

    async def edit_message(self, _chat, _mid, text):
        self.world.edits += 1
        self.world.logs.append(str(text))

    async def run_send_remote(self, _owner, payload):
        # Mirror the REAL run_send_remote: confirmed-sent recording is gated on
        # the payload key. If the engine passed the wrong key, nothing would be
        # marked sent — exactly the production bug this guards against.
        self.world.sends.append(payload)
        jid = payload.get("fm_job_id")
        if jid:
            for g in payload["recipients"]:
                fdb.mark_sent(jid, g)

    async def run_send(self, _owner, payload):
        self.world.sends.append(payload)
        jid = payload.get("fm_job_id")
        if jid:
            for g in payload["recipients"]:
                fdb.mark_sent(jid, g)

    async def _find_marker_local(self, _phone, _marker):
        return "saved", 99


def _fleet(world, phones, *, master=()):
    accs = []
    for i, p in enumerate(phones, start=1):
        accs.append({"id": 100 + i, "phone": p})
        world.workers[p] = {"id": i, "tag": f"#W{i}",
                            "is_master": p in master}
    _db.get_account = lambda aid: next(
        (a for a in accs if a["id"] == int(aid)), None)
    return accs


def _has(world, needle):
    return any(needle in t for t in world.logs)


def _setup():
    _LEECHED.clear()
    _SENT.clear()
    fm.JOBS.clear()


# --------------------------------------------------------------------------- #
# 1 — quota met, then it sends on its own
# --------------------------------------------------------------------------- #
def test_01_quota_met_then_sends():
    _setup()
    w = World(hit_every=2, grade_cycle=[fc.G_ONLINE])
    bot = FakeBot(w)
    accs = _fleet(w, ["98911"])
    jid = run_full(bot, 5, accs, "0913", 10, "text", "hi")
    ok(jid is not None, "the job started")
    fresh = fdb.fresh_count(jid, accs[0]["id"])
    ok(fresh >= 10, f"the account reached its own quota (got {fresh})")
    eq(len(w.sends), 1, "it sent without waiting for anyone else")
    ok(len(w.sends[0]["recipients"]) >= 10, "every fresh contact was queued")
    eq(w.sends[0]["order_by_presence"], False,
       "the freshness order is kept, not re-sorted by presence")
    ok(_has(w, "QUOTA MET"), "a QUOTA MET card was posted")
    ok(_has(w, "SEND STARTED"), "a SEND STARTED card was posted")


# --------------------------------------------------------------------------- #
# 2 — space exhausted before the quota: send what we have
# --------------------------------------------------------------------------- #
def test_02_short_still_sends():
    _setup()
    # prefix 0912345678 -> 1 digit left -> only 10 numbers exist
    w = World(hit_every=2, grade_cycle=[fc.G_ONLINE])
    bot = FakeBot(w)
    accs = _fleet(w, ["98912"])
    jid = fdb.create_job(5, "0912345678", 100, 1, 7, 0, "text", "hi",
                         [{"id": accs[0]["id"], "phone": "98912",
                           "worker_tag": "#W1"}])
    run(fm.run_job(bot, jid))
    rec = fdb.list_accounts(jid)[0]
    eq(rec["status"], fdb.A_DONE, "the account finished")
    ok(_has(w, "ENDED SHORT"), "it reported ending short")
    ok(len(w.sends) == 1, "it still sent what it found (owner's decision 2)")


# --------------------------------------------------------------------------- #
# 3 — a shot session is dropped and the others continue
# --------------------------------------------------------------------------- #
def test_03_shot_account_dropped_fleet_continues():
    _setup()
    # 98921 is shot on its very first probe call; 98922 is healthy. A small
    # quota so the healthy account finishes quickly.
    w = World(hit_every=2, grade_cycle=[fc.G_ONLINE],
              shoot_after={"98921": 0})
    bot = FakeBot(w)
    accs = _fleet(w, ["98921", "98922"])
    jid = run_full(bot, 5, accs, "0913", 6, "text", "hi")
    rows = {r["phone"]: r for r in fdb.list_accounts(jid)}
    eq(rows["98921"]["status"], fdb.A_SHOT, "the dead account is marked shot")
    ok(_has(w, "session shot"), "a precise shot card was posted")
    ok(rows["98922"]["status"] in (fdb.A_DONE, fdb.A_SENDING),
       "the healthy account carried on")
    ok(any(s_["phone"] == "98922" for s_ in w.sends),
       "the healthy account still sent")
    ok(not any(s_["phone"] == "98921" for s_ in w.sends),
       "the shot account did not send")


# --------------------------------------------------------------------------- #
# 4 — an old worker is called out, never silently zero
# --------------------------------------------------------------------------- #
def test_04_old_worker_is_reported():
    _setup()
    w = World(hit_every=2, old_worker={"#W1"})
    bot = FakeBot(w)
    accs = _fleet(w, ["98931"])
    jid = run_full(bot, 5, accs, "0913", 10, "text", "hi")
    rec = fdb.list_accounts(jid)[0]
    eq(rec["status"], fdb.A_WORKER_OLD, "the account is marked worker_old")
    ok(_has(w, "OLD code"), "the card says the worker is old")
    ok(_has(w, "Update All"), "it says what to do")
    ok(_has(w, "GIT_BRANCH"),
       "it warns that Update All needs the right branch configured")
    eq(len(w.sends), 0, "nothing was sent")


# --------------------------------------------------------------------------- #
# 5 — transient errors: retried, then paused, never fatal
# --------------------------------------------------------------------------- #
def test_05_transient_errors_retry():
    _setup()
    w = World(hit_every=2, grade_cycle=[fc.G_ONLINE], fail_times=2)
    bot = FakeBot(w)
    accs = _fleet(w, ["98941"])
    jid = run_full(bot, 5, accs, "0913", 6, "text", "hi")
    ok(_has(w, "probe block"), "each failed block was reported precisely")
    rec = fdb.list_accounts(jid)[0]
    ok(rec["status"] != fdb.A_SHOT, "a hiccup is not treated as a dead session")
    ok(fdb.fresh_count(jid, accs[0]["id"]) > 0, "it recovered and kept mining")


# --------------------------------------------------------------------------- #
# 6 / 17 / 18 / 19 / 20 — the up-front guards
# --------------------------------------------------------------------------- #
def test_06_worker_conflict_rule():
    ok(fc.worker_conflict([1], 1), "two accounts on one worker conflict")
    ok(not fc.worker_conflict([1], 2), "different workers are fine")


def test_17_18_19_20_validation_guards():
    eq(fm.validate("0913", 100, 1), ("", ""), "a sane job is accepted")
    ok(fm.validate("0913", 100, 0)[0], "no account is refused")
    ok(fm.validate("0", 100, 1)[0], "a 1-digit prefix is refused")
    ok(fm.validate("09123456789", 100, 1)[0], "an 11-digit prefix is refused")
    ok(fm.validate("0913", 0, 1)[0], "quota 0 is refused")
    ok(fm.validate("0913", -5, 1)[0], "a negative quota is refused")
    ok("impossible" in fm.validate("0912345678", 100, 1)[0],
       "a space of 10 with a quota of 100 is refused up front")


def test_refusal_posts_a_card_not_silence():
    _setup()
    w = World()
    bot = FakeBot(w)
    accs = _fleet(w, ["98951"])
    jid = run(fm.start_job(bot, 5, accs, "0912345678", 100, "text", "hi"))
    eq(jid, None, "an impossible job does not start")
    ok(_has(w, "cannot succeed"), "and it says why, loudly")
    ok(_has(w, "SHORTER prefix"), "with the fix")


# --------------------------------------------------------------------------- #
# 7 / 8 / 9 — restart recovery
# --------------------------------------------------------------------------- #
def test_07_restart_never_reprobes_a_block():
    _setup()
    jid = fdb.create_job(5, "09123456", 50, 3, 7, 0, "text", "", 
                         [{"id": 1, "phone": "p", "worker_tag": "#W1"}])
    first = fdb.lease_block(jid, 50)
    # a "restart": a brand new lease call must continue, not rewind
    second = fdb.lease_block(jid, 50)
    eq(first, (0, 50), "the first block starts at 0")
    eq(second, (50, 100), "after a restart the cursor continues")
    ok(second[0] >= first[1], "no index is ever handed out twice")


def test_08_ungraded_contacts_are_rescanned():
    _setup()
    jid = fdb.create_job(5, "0913", 10, 7, 7, 0, "text", "",
                         [{"id": 1, "phone": "p", "worker_tag": "#W1"}])
    fdb.add_contact(jid, 1, "9891", "u1")
    fdb.set_grades(jid, 1, {"u1": fc.G_UNKNOWN})
    eq([p["guid"] for p in fdb.pending_guids(jid, 1)], ["u1"],
       "an UNKNOWN contact stays pending for the next scan, not discarded")


def test_09_unsent_contacts_come_back():
    _setup()
    jid = fdb.create_job(5, "0913", 10, 7, 7, 0, "text", "",
                         [{"id": 1, "phone": "p", "worker_tag": "#W1"}])
    for g in ("s1", "s2"):
        fdb.add_contact(jid, 1, f"9891{g}", g)
    fdb.set_grades(jid, 1, {"s1": fc.G_ONLINE, "s2": fc.G_TODAY})
    fdb.mark_sent(jid, "s1")
    eq([r["guid"] for r in fdb.fresh_rows(jid, 1)], ["s2"],
       "only the unsent contact comes back")


def test_recover_relaunches_open_jobs():
    _setup()
    w = World()
    bot = FakeBot(w)
    _fleet(w, [])
    jid = fdb.create_job(5, "0913", 5, 7, 7, 0, "text", "", [])
    n = run(fm.recover(bot))
    ok(n >= 1, "an open job is picked up after a restart")
    fdb.set_status(jid, fdb.S_DONE)


# --------------------------------------------------------------------------- #
# 10 / 11 / 12 — freshness handling
# --------------------------------------------------------------------------- #
def test_11_empty_presence_is_not_discarded():
    """The owner's rule, end to end: a contact Rubika has not filled yet is
    graded UNKNOWN and re-scanned."""
    _setup()
    jid = fdb.create_job(5, "0913", 10, 7, 7, 0, "text", "",
                         [{"id": 1, "phone": "p", "worker_tag": "#W1"}])
    fdb.add_contact(jid, 1, "9891", "x1")
    eq(fdb.grade_counts(jid, 1)[fc.G_UNKNOWN], 1, "it starts UNKNOWN")
    eq(fdb.fresh_count(jid, 1), 0, "and does not count toward the quota")
    fdb.set_grades(jid, 1, {"x1": fc.G_ONLINE})
    eq(fdb.fresh_count(jid, 1), 1, "once Rubika fills it, it counts")


def test_12_stale_is_built_but_never_sent():
    _setup()
    w = World(hit_every=1, grade_cycle=[fc.G_STALE])
    bot = FakeBot(w)
    accs = _fleet(w, ["98961"])
    # a small space (prefix leaves 2 digits -> 100 numbers) so the all-stale
    # case exhausts quickly; the behaviour under test is "stale is built but
    # never sent", not how fast a big space drains.
    jid = run_full(bot, 5, accs, "091234567", 5, "text", "hi")
    aid = accs[0]["id"]
    ok(fdb.grade_counts(jid, aid)[fc.G_STALE] > 0, "stale contacts were built")
    eq(fdb.fresh_count(jid, aid), 0, "none of them is fresh")
    eq(len(w.sends), 0, "so nothing was sent")
    ok(_has(w, "no fresh contacts"), "and the reason is on a card")


def test_13_overshoot_is_allowed():
    _setup()
    w = World(hit_every=1, grade_cycle=[fc.G_ONLINE])
    bot = FakeBot(w)
    accs = _fleet(w, ["98971"])
    jid = run_full(bot, 5, accs, "0913", 3, "text", "hi")
    fresh = fdb.fresh_count(jid, accs[0]["id"])
    ok(fresh >= 3, "the quota was met")
    ok(fresh <= 3 + fc.LEASE_BLOCK,
       f"overshoot is bounded by one lease block (got {fresh})")


# --------------------------------------------------------------------------- #
# 14 — a fast and a slow account are independent
# --------------------------------------------------------------------------- #
def test_14_accounts_are_independent():
    _setup()
    w = World(hit_every=2, grade_cycle=[fc.G_ONLINE])
    bot = FakeBot(w)
    accs = _fleet(w, ["98981", "98982"])
    jid = run_full(bot, 5, accs, "0913", 5, "text", "hi")
    for a in accs:
        ok(fdb.fresh_count(jid, a["id"]) >= 5,
           f"{a['phone']} reached its OWN quota of 5")
    eq(len(w.sends), 2, "each account sent its own slice")
    g1 = set(w.sends[0]["recipients"])
    g2 = set(w.sends[1]["recipients"])
    eq(g1 & g2, set(), "the two accounts share NO contact")


# --------------------------------------------------------------------------- #
# 15 — manual stop
# --------------------------------------------------------------------------- #
def test_15_stop_halts_everything():
    _setup()
    w = World(hit_every=4, grade_cycle=[fc.G_ONLINE])
    bot = FakeBot(w)
    accs = _fleet(w, ["98991"])

    async def _go():
        # a huge quota so the job is still mining when we stop it
        jid = fdb.create_job(5, "0913", 10_000, 7, 7, 0, "text", "hi",
                             [{"id": accs[0]["id"], "phone": "98991",
                               "worker_tag": "#W1"}])
        task = asyncio.create_task(fm.run_job(bot, jid))
        await asyncio.sleep(0.2)
        fm.request_stop(jid)
        flag = fm.is_stopped(jid)         # check WHILE still running
        await asyncio.wait_for(task, timeout=6.0)
        return jid, flag

    jid, flag = run(_go())
    ok(flag, "the stop flag is set the moment a stop is requested")
    # run_job pops its in-memory ctl when it ends, so the durable status is the
    # lasting proof the stop took effect.
    eq(fdb.get_job(jid)["status"], fdb.S_STOPPED, "the job is marked stopped")
    eq(len(w.sends), 0, "a stop before the quota means nothing is sent")


# --------------------------------------------------------------------------- #
# 16 — duplicate guid from a retrying worker
# --------------------------------------------------------------------------- #
def test_16_duplicate_guid_is_a_noop():
    _setup()
    jid = fdb.create_job(5, "0913", 10, 7, 7, 0, "text", "",
                         [{"id": 1, "phone": "p", "worker_tag": "#W1"}])
    ok(fdb.add_contact(jid, 1, "9891", "dup"), "first insert counts")
    ok(not fdb.add_contact(jid, 1, "9891", "dup"), "the retry does not")
    eq(len(fdb.pending_guids(jid, 1)), 1, "the count is not inflated")


# --------------------------------------------------------------------------- #
# the no-duplicate-number guarantee, through the real engine
# --------------------------------------------------------------------------- #
def test_numbers_are_never_probed_twice_across_accounts():
    _setup()
    w = World(hit_every=3, grade_cycle=[fc.G_ONLINE])
    bot = FakeBot(w)
    accs = _fleet(w, ["97001", "97002", "97003"])
    probed = []
    orig = w.api

    async def spy(worker_w, path, payload):
        if path == "/contacts/add":
            probed.extend(payload["numbers"])
        return await orig(worker_w, path, payload)

    w.api = spy
    jid = run_full(bot, 5, accs, "0913", 4, "text", "hi")
    eq(len(probed), len(set(probed)),
       "no number was probed twice by any account")
    ok(len(probed) > 0, "numbers were actually probed")


def test_a_number_probed_before_is_skipped():
    """Layer 2: the historical ledger stops a repeat across JOBS."""
    _setup()
    w = World(hit_every=2, grade_cycle=[fc.G_ONLINE])
    bot = FakeBot(w)
    accs = _fleet(w, ["97010"])
    run_full(bot, 5, accs, "0913", 4, "text", "hi")
    first = set(_LEECHED)
    ok(first, "the first job recorded probed numbers in the ledger")

    probed2 = []
    orig = w.api

    async def spy(worker_w, path, payload):
        if path == "/contacts/add":
            probed2.extend(payload["numbers"])
        return await orig(worker_w, path, payload)

    w.api = spy
    run_full(bot, 5, accs, "0913", 4, "text", "hi")
    repeat = {bot.rb.normalize_phone(p) for p in probed2} & first
    eq(repeat, set(),
       "the second job never re-probed a number from the first")


# --------------------------------------------------------------------------- #
# cards: one live card, edited; plus one report per account
# --------------------------------------------------------------------------- #
def test_one_live_card_is_edited_not_respammed():
    _setup()
    w = World(hit_every=2, grade_cycle=[fc.G_ONLINE])
    bot = FakeBot(w)
    accs = _fleet(w, ["97020"])
    jid = run_full(bot, 5, accs, "0913", 8, "text", "hi")
    live = [t for t in w.logs if t.startswith("⛏ Fresh Miner\n")
            or t.startswith("✅ Fresh Miner\n")]
    ok(w.edits >= 1, "the live card was EDITED, not re-posted")
    ok(len(live) >= 1, "a live card exists")
    reports = [t for t in w.logs if "Fresh Miner — Report" in t]
    eq(len(reports), 1, "exactly ONE report card per account")
    ok("Per fresh" in reports[0], "the report carries the cost analysis")


def test_local_account_uses_one_serialised_connection():
    """The real-runtime bug: for a LOCAL (master) account, mining and verifying
    run concurrently. If each opened its own raw client there would be TWO
    connections to one session at once — account_conn calls that the #1 cause
    of INVALID_AUTH. The local probe and grade must go through account_conn so
    the per-account lock serialises them to ONE connection, like Pool Brain."""
    _setup()
    _ac_inflight.clear()
    _ac_max_inflight.clear()
    import send_order as so
    w = World(hit_every=2, grade_cycle=[fc.G_ONLINE])
    bot = FakeBot(w)
    accs = _fleet(w, ["97100"], master={"97100"})   # LOCAL account

    real_fetch = so._fetch

    async def fake_fetch(_client, what):
        # the grade path asks for "contacts"; serve the ones add_contact built
        return list(w.local_contacts.values()) if what == "contacts" else []

    so._fetch = fake_fetch
    try:
        jid = run_full(bot, 5, accs, "0913", 6, "text", "hi")
    finally:
        so._fetch = real_fetch

    aid = accs[0]["id"]
    ok(fdb.fresh_count(jid, aid) >= 6, "the local account reached its quota")
    ok(len(w.sends) == 1, "it sent its slice")
    peak = _ac_max_inflight.get("97100", 0)
    ok(peak <= 1,
       f"never more than ONE connection to the local session (peak={peak})")
    ok(peak >= 1, "the account_conn path was actually used (not a raw client)")

    # Source-level guard: a raw client is invisible to the in-flight counter
    # above, so assert directly that BOTH local branches go through
    # account_conn.call. This is what actually prevents the double-connection.
    eng = open(os.path.join(_ROOT, "rubika", "fresh_miner.py"),
               encoding="utf-8").read()
    probe = eng[eng.index("async def _probe"):eng.index("async def _verify_loop")]
    grade = eng[eng.index("async def _grade"):eng.index("async def _send_phase")]
    ok("account_conn.call" in probe,
       "the LOCAL probe uses account_conn.call, not a raw client")
    ok("account_conn.call" in grade,
       "the LOCAL grade uses account_conn.call, not a raw client")
    ok("rb.open_client" not in probe and "rb.open_client" not in grade,
       "neither local path opens a raw client that could race the warm one")


def test_stop_propagates_to_stop_flags_for_the_send_phase():
    """A stop must halt the SEND phase too. run_send/run_send_remote only react
    to bot.stop_flags[account_id], so request_stop(bot=...) must raise them."""
    _setup()
    w = World(hit_every=2, grade_cycle=[fc.G_ONLINE])
    bot = FakeBot(w)
    bot.stop_flags = {}
    accs = _fleet(w, ["97110", "97111"])
    jid = fdb.create_job(5, "0913", 5, 7, 7, 0, "text", "hi",
                         [{"id": a["id"], "phone": a["phone"],
                           "worker_tag": "#W1"} for a in accs])
    fm.request_stop(jid, bot=bot)
    for a in accs:
        ok(bot.stop_flags.get(a["id"]) is True,
           f"stop_flags raised for {a['phone']} so its send leg halts")
    ok(fm.is_stopped(jid), "the job's own stop flag is set too")


def test_file_caption_method_uploads_then_forwards_to_fresh():
    """The owner's actual send method: File + Caption auto-upload. The file is
    uploaded to the account's Saved Messages first (caption_file), then the
    caption is used as the forward marker for the FRESH contacts only."""
    _setup()
    _cf_state["uploaded"] = 0
    _cf_state["has"] = True
    w = World(hit_every=2, grade_cycle=[fc.G_ONLINE])
    bot = FakeBot(w)
    accs = _fleet(w, ["97200"])            # remote account
    jid = run_full(bot, 5, accs, "0913", 6, "file", "")
    ok(_cf_state["uploaded"] >= 1, "the file was uploaded before sending")
    eq(len(w.sends), 1, "one send leg ran")
    s = w.sends[0]
    eq(s.get("marker"), "MY-CAPTION", "the caption is used as the forward marker")
    eq(s.get("mode"), "marker", "file mode forwards (not plain text)")
    ok(len(s["recipients"]) >= 6, "it sent to the fresh contacts")
    ok(fdb.sent_count(jid, accs[0]["id"]) > 0, "confirmed sends were recorded")


def test_file_method_refused_when_no_file_set():
    """Picking file mode with no file set must fail with a clear card, never a
    silent nothing."""
    _setup()
    _cf_state["has"] = False
    try:
        w = World(hit_every=2, grade_cycle=[fc.G_ONLINE])
        bot = FakeBot(w)
        accs = _fleet(w, ["97210"])
        jid = run_full(bot, 5, accs, "0913", 6, "file", "")
        eq(len(w.sends), 0, "nothing is sent when no file is set")
        ok(_has(w, "no File + Caption is set"), "a clear reason is posted")
    finally:
        _cf_state["has"] = True


def test_sent_recording_fires_and_mirrors_global_ledger():
    """The fm_job_id bug: if the send payload used the wrong key, nothing would
    be marked sent and the global ledger would never fill. Prove both happen."""
    _setup()
    w = World(hit_every=2, grade_cycle=[fc.G_ONLINE])
    bot = FakeBot(w)
    accs = _fleet(w, ["97040"])
    jid = run_full(bot, 5, accs, "0913", 6, "text", "hi")
    aid = accs[0]["id"]
    sent = fdb.sent_count(jid, aid)
    ok(sent > 0, f"confirmed sends were recorded (got {sent})")
    eq(sent, len(w.sends[0]["recipients"]),
       "every handed-off recipient was marked sent")
    # the send payload carried the key the real loops read
    ok("fm_job_id" in w.sends[0], "the engine set fm_job_id on the payload")
    ok(_SENT, "the GLOBAL sent-ledger was mirrored (no re-message by any job)")
    # a re-queue now returns nothing — those contacts are done
    eq(fdb.fresh_rows(jid, aid, unsent_only=True), [],
       "sent contacts do not come back on a re-run")


def test_fleet_card_used_for_multiple_accounts():
    _setup()
    w = World(hit_every=2, grade_cycle=[fc.G_ONLINE])
    bot = FakeBot(w)
    accs = _fleet(w, ["97030", "97031"])
    jid = run_full(bot, 5, accs, "0913", 4, "text", "hi")
    ok(any("Fresh Miner — Pool" in t for t in w.logs),
       "a fleet run uses the ONE fleet card")
    reports = [t for t in w.logs if "Fresh Miner — Report" in t]
    eq(len(reports), 2, "one report per account")


def main():
    if "--selftest" not in sys.argv:
        print("usage: fresh_scenario_test.py --selftest")
        return 0
    for fn in (test_01_quota_met_then_sends,
               test_02_short_still_sends,
               test_03_shot_account_dropped_fleet_continues,
               test_04_old_worker_is_reported,
               test_05_transient_errors_retry,
               test_06_worker_conflict_rule,
               test_17_18_19_20_validation_guards,
               test_refusal_posts_a_card_not_silence,
               test_07_restart_never_reprobes_a_block,
               test_08_ungraded_contacts_are_rescanned,
               test_09_unsent_contacts_come_back,
               test_recover_relaunches_open_jobs,
               test_11_empty_presence_is_not_discarded,
               test_12_stale_is_built_but_never_sent,
               test_13_overshoot_is_allowed,
               test_14_accounts_are_independent,
               test_15_stop_halts_everything,
               test_16_duplicate_guid_is_a_noop,
               test_numbers_are_never_probed_twice_across_accounts,
               test_a_number_probed_before_is_skipped,
               test_one_live_card_is_edited_not_respammed,
               test_local_account_uses_one_serialised_connection,
               test_stop_propagates_to_stop_flags_for_the_send_phase,
               test_file_caption_method_uploads_then_forwards_to_fresh,
               test_file_method_refused_when_no_file_set,
               test_sent_recording_fires_and_mirrors_global_ledger,
               test_fleet_card_used_for_multiple_accounts):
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
