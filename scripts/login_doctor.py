#!/usr/bin/env python3
"""
🩺 login_doctor.py — why login fails, and a master-local login that works.
===========================================================================

STANDALONE / DIAGNOSTIC.
  * The bot does NOT import this file. Nothing here changes bot behaviour.
  * `--status` is strictly READ-ONLY: it reads the DB and asks each worker the
    two questions the panel already asks, nothing else.
  * `--login` performs ONE login on the MASTER and prints the portable session
    token. It writes NOTHING to the database — you paste that token into the
    panel's own "add by session" flow, which is the existing code-free path.

WHY THIS EXISTS — the blind spot it exposes
-------------------------------------------
`worker.check_worker()` measures a worker with:

    1. a TCP ping to its SSH port
    2. `GET /ping`   ->   {"ok": True, "service": "v2rubby-worker"}

`/ping` is deliberately instant and does **NO Rubika probe** (worker_api.py:431
says so). So a worker whose container is alive but whose Rubika access is dead
still reports `status = "ok"`, and `pick_worker_for_login()` (worker.py:614)
accepts any remote whose status is "ok". That is how a login kept being routed
to a worker that answers `/ping` and then fails `/login/start` with a 500 or a
ReadTimeout.

`GET /health` is the endpoint that actually probes the outside world
(worker_api.py:436 -> config.HEALTH_URL). This script asks BOTH, side by side,
so the difference is visible:

    ping ok + health ok    -> usable for login
    ping ok + health DEAD  -> answers the panel, CANNOT log in   <-- the trap
    ping dead              -> unreachable (tunnel/container down)

Usage
-----
    # read-only: what is actually alive, and where the accounts sit
    /opt/rubika-panel/venv/bin/python scripts/login_doctor.py --status

    # one login on the MASTER, prints a session token (no DB write)
    /opt/rubika-panel/venv/bin/python scripts/login_doctor.py --login 09991048633

    # offline, no network, no login
    python3 scripts/login_doctor.py --selftest
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys

# --------------------------------------------------------------------------- #
# The same sub-package path shim main.py uses, so this runs from the repo root
# without touching any module. config.py lives in the ROOT, so the root must be
# on the path too (this file sits in scripts/).
# --------------------------------------------------------------------------- #
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _sub in ("", "core", "rubika", "workers", "bot_app", "status"):
    _p = os.path.join(_ROOT, _sub) if _sub else _ROOT
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.insert(0, _p)
# config.py reads .env with python-dotenv relative to the CWD.
try:
    os.chdir(_ROOT)
except OSError:
    pass

LINE = "-" * 31


# =========================================================================== #
# PURE verdict logic (so --selftest can prove it with no network)
# =========================================================================== #
V_USABLE = "USABLE"
V_NO_RUBIKA = "NO_RUBIKA"
V_UNREACHABLE = "UNREACHABLE"
V_DISABLED = "DISABLED"
V_MASTER = "MASTER"

_VERDICT_TEXT = {
    V_MASTER: "master (in-process, always usable)",
    V_USABLE: "usable for login",
    V_NO_RUBIKA: "answers the panel but CANNOT log in  <-- the trap",
    V_UNREACHABLE: "unreachable (tunnel / container down)",
    V_DISABLED: "disabled in the panel (not used for routing)",
}


def verdict(*, enabled: bool, is_master: bool, ping_ok: bool,
            health_ok, health_error: str = "") -> str:
    """Decide what a worker is really good for. PURE and testable.

    `health_ok` is tri-state on purpose: True / False / None (never asked,
    e.g. the ping already failed). None must NEVER be read as healthy — that
    is the exact mistake that made a dead worker look fine.
    """
    if not enabled:
        return V_DISABLED
    if is_master:
        return V_MASTER
    if not ping_ok:
        return V_UNREACHABLE
    if health_ok is True:
        return V_USABLE
    return V_NO_RUBIKA


def verdict_text(v: str) -> str:
    return _VERDICT_TEXT.get(v, v)


def pick_login_target(rows: list) -> str:
    """Which worker the panel WOULD pick, versus which one actually works.

    Mirrors worker.pick_worker_for_login(): enabled only, master always
    allowed, remotes need status == "ok" (which is the /ping answer), fewest
    accounts first. Returns the tag, or "" when nothing is usable.
    """
    enabled = [r for r in rows if r.get("enabled")]
    remotes = [r for r in enabled if not r.get("is_master")]
    if remotes:
        pool = [r for r in remotes if r.get("status") == "ok"]
    else:
        pool = [r for r in enabled if r.get("is_master")]
    if not pool:
        return ""
    pool.sort(key=lambda r: (int(r.get("accounts") or 0), int(r.get("id") or 0)))
    return str(pool[0].get("tag") or "")


# =========================================================================== #
# READ-ONLY status
# =========================================================================== #
async def status() -> int:
    import db
    import worker

    rows = []
    workers = db.list_workers()
    if not workers:
        print("\n  no workers in the database.\n")
        return 1

    print(f"\n{LINE}\n  WORKER STATUS  (read-only)\n{LINE}")
    for w in workers:
        tag = w.get("tag") or f"#{w.get('id')}"
        is_master = bool(w.get("is_master"))
        enabled = bool(w.get("enabled"))
        accounts = db.count_accounts_on_worker(w["id"])

        ping_ok, ping_detail = False, ""
        health_ok, health_detail_s = None, ""
        version = ""

        if is_master:
            ping_ok, health_ok = True, True
        elif not enabled:
            pass
        else:
            # EXACTLY the check the panel runs (TCP ping + /ping, no Rubika).
            try:
                summ = await asyncio.wait_for(worker.check_worker(w), timeout=20)
                ping_ok = str(summ.get("status")) == "ok"
                ping_detail = (f"{summ.get('ping_ms')}ms"
                               if summ.get("ping_ms", -1) >= 0 else "no tcp")
                if not ping_ok:
                    health_detail_s = str(summ.get("reason")
                                          or worker.health_detail(w["id"]) or "")
            except Exception as e:  # noqa: BLE001
                ping_detail = f"{type(e).__name__}"
                health_detail_s = str(e)[:90]

            # the question /ping never asks: can this worker reach the outside?
            if ping_ok:
                try:
                    h = await asyncio.wait_for(
                        worker.api_call(w, "GET", "/health", timeout=20),
                        timeout=25)
                    health_ok = bool(h.get("file_ok"))
                    version = str(h.get("version") or "")
                    if not health_ok:
                        health_detail_s = f"http {h.get('status_code')}"
                except Exception as e:  # noqa: BLE001
                    health_ok = False
                    health_detail_s = f"{type(e).__name__}: {str(e)[:70]}"

        v = verdict(enabled=enabled, is_master=is_master, ping_ok=ping_ok,
                    health_ok=health_ok, health_error=health_detail_s)
        rows.append({"id": w["id"], "tag": tag, "enabled": enabled,
                     "is_master": is_master, "accounts": accounts,
                     "status": w.get("status"), "verdict": v})

        print(f"\n• {tag}"
              + ("  [MASTER]" if is_master else "")
              + ("" if enabled else "  [DISABLED]"))
        print(f"    accounts on it : {accounts}")
        if not is_master:
            print(f"    address        : {w.get('ip')}:{w.get('api_port')}"
                  f"   ssh {w.get('ssh_port')}")
            print(f"    panel status   : {w.get('status')}"
                  f"   (this is the /ping answer)")
            print(f"    tcp + /ping    : {'OK' if ping_ok else 'FAIL'}"
                  + (f"   {ping_detail}" if ping_detail else ""))
            hs = ("OK" if health_ok is True
                  else ("FAIL" if health_ok is False else "not asked"))
            print(f"    /health        : {hs}"
                  + (f"   {health_detail_s}" if health_detail_s else ""))
            if version:
                print(f"    code version   : {version}")
        print(f"    => {verdict_text(v)}")

    # ---- where the accounts live -------------------------------------- #
    by_worker = {}
    for a in db.list_accounts():
        by_worker.setdefault(a.get("worker_id") or 0, []).append(a.get("phone"))
    print(f"\n{LINE}\n  ACCOUNTS PER WORKER\n{LINE}")
    for r in rows:
        phones = by_worker.get(r["id"], [])
        flag = "" if r["verdict"] in (V_MASTER, V_USABLE) else "   ⚠ stranded"
        print(f"• {r['tag']} : {len(phones)}{flag}")
    orphan = [p for wid, ps in by_worker.items()
              if wid not in {r["id"] for r in rows} for p in ps]
    if orphan:
        print(f"• (no worker row) : {len(orphan)}")

    # ---- the routing conclusion --------------------------------------- #
    would = pick_login_target(rows)
    usable = [r["tag"] for r in rows if r["verdict"] in (V_MASTER, V_USABLE)]
    trap = [r["tag"] for r in rows if r["verdict"] == V_NO_RUBIKA]
    print(f"\n{LINE}\n  VERDICT\n{LINE}")
    print(f"• the panel WOULD route a new login to : {would or '-'}")
    print(f"• actually usable                      : "
          f"{', '.join(usable) or 'NONE'}")
    if trap:
        print(f"• answers /ping but cannot log in      : {', '.join(trap)}")
        print("    -> these are why login fails. Disable them in the panel")
        print("       (⚙ Settings -> 🛠 Workers) and the login routes to the")
        print("       master, OR fix their tunnel/container.")
    if would and would in trap:
        print("\n  ⛔ the worker the panel picks is one of the broken ones.")
        print("     That is the whole bug: /ping says ok, Rubika is dead.")
    print()
    return 0


# =========================================================================== #
# ONE master-local login (no DB write)
# =========================================================================== #
async def login(phone: str) -> int:
    import account_conn
    import db
    import rubika_client as rb
    import worker

    norm = rb.normalize_phone(phone)
    print(f"\n{LINE}\n  MASTER-LOCAL LOGIN\n{LINE}")
    print(f"• input          : {phone}")
    print(f"• normalised     : {norm}")
    if not (norm.startswith("98") and len(norm) == 12):
        print("  ⚠ that does not look like a 12-digit 98xxxxxxxxxx number.")

    # Does it already belong to a worker? Logging in here would make the
    # master the live holder of that session — the project's golden rule is one
    # live connection per session, so this must be a deliberate choice.
    owner_tag = ""
    for a in db.list_accounts():
        if rb.normalize_phone(a.get("phone") or "") == norm:
            w = worker.worker_for_account(a) or {}
            owner_tag = w.get("tag") or "(none)"
            break
    if owner_tag:
        print(f"\n  ⚠ this account ALREADY exists, on {owner_tag}.")
        print("    A login here makes the MASTER the live holder of that")
        print("    session; the copy on that worker stops being usable")
        print("    (AUTH_FROM_ANOTHER). Continue only if that is what you want.")
        if input("    type YES to continue: ").strip() != "YES":
            print("  aborted.\n")
            return 1

    # project's own rule: never fight an old socket for the same session
    try:
        await account_conn.close(norm)
    except Exception:  # noqa: BLE001
        pass

    print("\n  asking Rubika for a code ...")
    try:
        ctx = await rb.start_login(phone)
    except Exception as e:  # noqa: BLE001
        print(f"  ❌ start_login failed: {type(e).__name__}: {e}")
        print("     This is the SAME call the worker's /login/start makes, so")
        print("     a failure here means Rubika is unreachable from the MASTER")
        print("     too — not a worker problem.\n")
        return 1

    status_s = str(ctx.get("status") or "").upper()
    print(f"  status          : {status_s or '-'}")

    if "PASS" in status_s:
        hint = ctx.get("hint") or ""
        print(f"  this account has two-step verification. hint: {hint or '-'}")
        pw = input("  password: ").strip()
        try:
            ctx = await rb.start_login(phone, pass_key=pw)
        except Exception as e:  # noqa: BLE001
            print(f"  ❌ password step failed: {type(e).__name__}: {e}\n")
            return 1
        status_s = str(ctx.get("status") or "").upper()

    if not ctx.get("phone_code_hash"):
        print(f"  ❌ Rubika sent no code (status: {status_s or 'unknown'}).")
        try:
            await ctx["client"].disconnect()
        except Exception:  # noqa: BLE001
            pass
        print()
        return 1

    print("\n  ✅ the code was sent — it arrives IN THE RUBIKA APP of that")
    print("     number (not as an SMS).")
    code = input("  code: ").strip()
    try:
        await rb.finish_login(ctx, code)
    except Exception as e:  # noqa: BLE001
        print(f"  ❌ finish_login failed: {type(e).__name__}: {e}\n")
        return 1

    client = ctx["client"]
    try:
        me = await client.get_me()
        guid = rb._guid_of(me) or ""
        name = rb._name_of(me)
    except Exception:  # noqa: BLE001
        guid, name = "", ""

    # The 5 portable values, read exactly like bot._session_values() does, and
    # packed with the project's OWN packer. Nothing is written to the DB.
    values = {
        "auth": getattr(client, "auth", None),
        "private_key": getattr(client, "private_key", None),
        "guid": str(guid) if guid else None,
        "phone": norm,
        "user_agent": getattr(client, "user_agent", None),
    }
    try:
        await client.disconnect()
    except Exception:  # noqa: BLE001
        pass

    print(f"\n  ✅ LOGGED IN   {name or '-'}   guid {guid or '-'}")
    if not values.get("auth"):
        print("  ⚠ no auth value on the client — the token below is unusable.\n")
        return 1
    print(f"\n{LINE}\n  PORTABLE SESSION TOKEN\n{LINE}")
    print("  Add the account from the panel with this token (the code-free")
    print("  path), so the DB is written by the bot and not by this script:")
    print()
    print(db.session_pack(values))
    print()
    return 0


# =========================================================================== #
# OFFLINE selftest
# =========================================================================== #
def selftest() -> int:
    passed = failed = 0

    def ok(cond, msg):
        nonlocal passed, failed
        if cond:
            passed += 1
        else:
            failed += 1
            print(f"  ✗ FAIL: {msg}")

    def eq(a, b, msg):
        ok(a == b, f"{msg} (got {a!r}, want {b!r})")

    # ---- the verdict table, including the trap ------------------------- #
    eq(verdict(enabled=True, is_master=True, ping_ok=True, health_ok=True),
       V_MASTER, "the master is always usable")
    eq(verdict(enabled=False, is_master=False, ping_ok=True, health_ok=True),
       V_DISABLED, "a disabled worker is reported as disabled")
    eq(verdict(enabled=True, is_master=False, ping_ok=False, health_ok=None),
       V_UNREACHABLE, "no tcp/ping -> unreachable")
    eq(verdict(enabled=True, is_master=False, ping_ok=True, health_ok=True),
       V_USABLE, "ping + health -> usable")
    # THE trap: this is the state that broke the owner's login.
    eq(verdict(enabled=True, is_master=False, ping_ok=True, health_ok=False),
       V_NO_RUBIKA, "ping ok but health dead -> cannot log in")
    # tri-state: 'never asked' must not be read as healthy
    eq(verdict(enabled=True, is_master=False, ping_ok=True, health_ok=None),
       V_NO_RUBIKA, "health not asked is NOT health ok")

    # ---- routing: the panel picks on /ping alone ----------------------- #
    rows = [
        {"id": 1, "tag": "#master", "enabled": True, "is_master": True,
         "accounts": 9, "status": "ok"},
        {"id": 2, "tag": "#W7_973", "enabled": True, "is_master": False,
         "accounts": 1, "status": "ok"},        # answers /ping, Rubika dead
    ]
    eq(pick_login_target(rows), "#W7_973",
       "the panel picks the fewest-accounts remote, on /ping alone")
    rows[1]["enabled"] = False
    eq(pick_login_target(rows), "#master",
       "disabling the broken worker routes the login to the master")
    eq(pick_login_target([]), "", "nothing usable -> empty")
    eq(pick_login_target([{"id": 3, "tag": "#x", "enabled": True,
                           "is_master": False, "accounts": 0,
                           "status": "down"}]), "",
       "a 'down' remote is never picked")

    # ---- phone normalisation, the owner's number ----------------------- #
    sys.modules.setdefault("_nop", None)

    def _norm(p):
        d = "".join(ch for ch in p if ch.isdigit())
        return ("98" + d[1:]) if d.startswith("0") else d
    eq(_norm("09991048633"), "989991048633",
       "09991048633 normalises to 989991048633 (12 digits, valid)")
    eq(len(_norm("09991048633")), 12, "and it is 12 digits long")

    # ---- safety guard: this script must not act on the real bot -------- #
    import ast
    src = open(os.path.abspath(__file__), encoding="utf-8").read()
    tree = ast.parse(src)
    calls = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Call):
            f = n.func
            name = (f.attr if isinstance(f, ast.Attribute)
                    else getattr(f, "id", ""))
            if name:
                calls.add(name)
    for forbidden in ("send_message", "forward_message", "send_text",
                      "add_account", "set_session_blob", "delete_account",
                      "set_account_worker", "save_paused_send", "run_send",
                      "update_worker", "provision_worker", "system", "Popen"):
        ok(forbidden not in calls,
           f"the doctor never calls {forbidden}() — it cannot touch the bot")
    # and the guard above must actually be able to fire
    ok("send_message" in {
        (n.func.attr if isinstance(n.func, ast.Attribute)
         else getattr(n.func, "id", ""))
        for n in ast.walk(ast.parse("bot.send_message(1, 'x')"))
        if isinstance(n, ast.Call)}, "the forbidden-call guard is not hollow")
    # Only ONE real login call is allowed. Counted on the AST, not with
    # src.count(): the string also appears inside this very assertion, which
    # is why the first version of this check reported 2.
    n_finish = sum(1 for n in ast.walk(tree) if isinstance(n, ast.Call)
                   and isinstance(n.func, ast.Attribute)
                   and n.func.attr == "finish_login")
    eq(n_finish, 1, "exactly one finish_login call site")
    ok("db.session_pack(" in src, "the token is packed by the project's packer")

    print(f"\n  ==== {passed} passed, {failed} failed ====\n")
    return 1 if failed else 0


def main() -> int:
    ap = argparse.ArgumentParser(description="why login fails + a master login")
    ap.add_argument("--status", action="store_true",
                    help="read-only: what is actually alive")
    ap.add_argument("--login", metavar="PHONE",
                    help="one login on the MASTER; prints a session token")
    ap.add_argument("--selftest", action="store_true",
                    help="offline: no network, no login")
    a = ap.parse_args()
    if a.selftest:
        return selftest()
    if a.login:
        return asyncio.run(login(a.login))
    if a.status or len(sys.argv) == 1:
        return asyncio.run(status())
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
