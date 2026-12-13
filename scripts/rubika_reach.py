#!/usr/bin/env python3
"""
📡 rubika_reach.py — can THIS server run the panel at all?
===========================================================

STANDALONE. Pure standard library, ONE file, no pip, no venv, no project.
Copy it to a bare server and run it with plain `python3`. Read-only: it opens
TCP/TLS connections and nothing else — no login, no account, no Rubika API
call that changes anything.

WHY IT EXISTS
-------------
On 2026-12-10 every account on the fleet stopped working. The traceback was
inside rubpy, before a single line of project code ran:

    rubpy/network.py:156  in get_dcs
        async with self.session.get(url, proxy=self.client.proxy) as response:
    TimeoutError
    Failed to retrieve Data Centers (attempt 1/5 ... 4/5)

`get_dcs()` is rubpy's FIRST network call. Measured from the master and from
all three workers (46.8.226.22 / 46.8.226.33 / 45.38.60.138):

    getdcmess.iranlms.ir       5.106.6.45    TCP FAIL TimeoutError after 8006ms
    m.rubika.ir                5.106.10.78   TCP FAIL TimeoutError after 8008ms
    upmessenger490.iranlms.ir  5.106.23.18   TCP FAIL TimeoutError after 8008ms

DNS resolved fine, the IPs were correct Iranian addresses, TCP 443 never
connected. Nothing in the code can fix that — so before trusting a NEW server,
measure it.

WHAT IT SEPARATES (this is the whole point)
-------------------------------------------
Three groups of targets, so a failure can be attributed instead of guessed:

  1. CONTROL      non-Iranian hosts. Proves the server has internet at all.
                  Without this, "Rubika is blocked" and "the box has no
                  network" look identical.
  2. IRAN CONTROL big Iranian sites that are NOT Rubika. Proves whether Iran
                  is reachable from here at all.
  3. RUBIKA       exactly what rubpy needs, including the getDCs host.

    internet ok · rubika ok              -> USABLE
    internet ok · rubika dead · iran ok  -> Rubika is refusing THIS IP
    internet ok · rubika dead · iran dead-> the route to Iran is filtered
    internet dead                        -> no verdict, fix the box first

Usage
-----
    python3 rubika_reach.py              # the full probe
    python3 rubika_reach.py --json out.json
    python3 rubika_reach.py --timeout 12
    python3 rubika_reach.py --selftest   # offline, no network at all
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import ssl
import sys
import time

# --------------------------------------------------------------------------- #
# Targets. The Rubika group is NOT guesswork: getdcmess/m.rubika.ir come from
# rubpy's own network.py (the only hosts it contains), and the upmessenger node
# is config.HEALTH_URL. The IPs are what the fleet resolved on 2026-12-10 and
# are probed DIRECTLY too, so a poisoned resolver on a new box is still caught.
# --------------------------------------------------------------------------- #
G_CONTROL = "control (plain internet)"
G_IRAN = "iran, NOT rubika"
G_RUBIKA = "rubika (what rubpy needs)"

TARGETS = [
    # (group, host, port, known_ip_or_empty, note)
    (G_CONTROL, "cloudflare.com", 443, "", ""),
    # no known_ip: Cloudflare legitimately answers on 1.1.1.1 / 1.0.0.1, and
    # flagging that as a mismatch was pure noise.
    (G_CONTROL, "one.one.one.one", 443, "", ""),
    (G_IRAN, "digikala.com", 443, "", "big Iranian site"),
    (G_IRAN, "aparat.com", 443, "", "big Iranian site"),
    (G_RUBIKA, "getdcmess.iranlms.ir", 443, "5.106.6.45", "<- rubpy get_dcs"),
    (G_RUBIKA, "m.rubika.ir", 443, "5.106.10.78", ""),
    (G_RUBIKA, "upmessenger490.iranlms.ir", 443, "5.106.23.18", "HEALTH_URL"),
    # port 80 as well: it is sometimes open when 443 is not, which tells us the
    # filtering is per-port rather than per-route.
    (G_RUBIKA, "getdcmess.iranlms.ir", 80, "5.106.6.45", "same host, port 80"),
]

# --------------------------------------------------------------------------- #
# Verdicts (pure, so --selftest can prove every branch offline)
# --------------------------------------------------------------------------- #
V_USABLE = "USABLE"
V_RUBIKA_BLOCKS = "RUBIKA_BLOCKS_THIS_IP"
V_ROUTE_FILTERED = "ROUTE_TO_IRAN_FILTERED"
V_NO_INTERNET = "NO_INTERNET"

_ADVICE = {
    V_USABLE: [
        "this server CAN reach Rubika — it is usable for the panel.",
    ],
    V_RUBIKA_BLOCKS: [
        "Iran is reachable from here but Rubika is not, so Rubika is",
        "refusing THIS address specifically. A different abroad server in",
        "another range may work; an Iran worker definitely will.",
    ],
    V_ROUTE_FILTERED: [
        "nothing in Iran answers from this server: the abroad->Iran route is",
        "filtered, not Rubika. Another server in the same datacenter will",
        "behave the same. Use an Iran box as the worker (scripts/",
        "iran_tunnel.sh) — it dials OUT to the master, which is the direction",
        "that still works.",
    ],
    V_NO_INTERNET: [
        "this box has no working outbound internet, so nothing about Rubika",
        "can be concluded. Fix the network/DNS first and re-run.",
    ],
}


def verdict(*, internet_ok: bool, iran_ok: bool, rubika_ok: bool) -> str:
    """PURE. `iran_ok` / `rubika_ok` mean "at least one host in that group
    answered". Order matters: no internet must win, otherwise a dead box is
    reported as a Rubika block."""
    if not internet_ok:
        return V_NO_INTERNET
    if rubika_ok:
        return V_USABLE
    if iran_ok:
        return V_RUBIKA_BLOCKS
    return V_ROUTE_FILTERED


def advice(v: str) -> list:
    return list(_ADVICE.get(v, []))


# A TCP connect that completes faster than this cannot have crossed a border.
# Rubika's IPs are in Iran; from any server abroad the round trip is tens of
# milliseconds at minimum. Anything under this was answered by something LOCAL.
IMPLAUSIBLE_MS = 5


def row_reachable(row: dict) -> bool:
    """Is this target REALLY reachable? PURE.

    A bare TCP accept is not proof. Measured while writing this script: an
    environment with a transparent egress proxy accepted TCP to every host,
    including Iranian ones, in 0ms and then failed every TLS handshake. Reading
    that as "reachable" reported a server as USABLE when nothing was reachable
    at all.

    So for a TLS port the TLS HANDSHAKE is the signal — it is end-to-end and a
    middlebox cannot fake it without its own certificate. For a plain port,
    TCP is all there is, so an implausibly fast connect is rejected instead.
    """
    if not row.get("tcp_ok"):
        return False
    if int(row.get("port") or 0) == 443:
        return row.get("tls_ok") is True
    return int(row.get("tcp_ms", -1)) >= IMPLAUSIBLE_MS


def local_interception(results: list) -> bool:
    """Every single TCP connect answered implausibly fast => something local is
    terminating the connections, so NONE of these numbers mean anything."""
    tcp = [r for r in results if r.get("tcp_ok")]
    if len(tcp) < 2:
        return False
    return all(int(r.get("tcp_ms", 999)) < IMPLAUSIBLE_MS for r in tcp)


def group_ok(results: list, group: str) -> bool:
    """Did ANY host of this group prove end-to-end reachability?"""
    return any(row_reachable(r) for r in results if r.get("group") == group)


def summarise(results: list) -> dict:
    """PURE: turn raw probe rows into the verdict inputs."""
    internet = group_ok(results, G_CONTROL)
    iran = group_ok(results, G_IRAN)
    rubika = group_ok(results, G_RUBIKA)
    return {"internet_ok": internet, "iran_ok": iran, "rubika_ok": rubika,
            "verdict": verdict(internet_ok=internet, iran_ok=iran,
                               rubika_ok=rubika)}


# --------------------------------------------------------------------------- #
# Probing
# --------------------------------------------------------------------------- #
def resolve(host: str):
    try:
        return socket.gethostbyname(host), ""
    except Exception as e:  # noqa: BLE001
        return "", f"{type(e).__name__}"


def probe_one(group: str, host: str, port: int, known_ip: str, note: str,
              timeout: float) -> dict:
    """TCP, then TLS when the port is 443. Never raises."""
    row = {"group": group, "host": host, "port": port, "note": note,
           "ip": "", "dns_error": "", "tcp_ok": False, "tcp_ms": -1,
           "tcp_error": "", "tls_ok": None, "tls_error": "", "tls_version": "",
           "ip_mismatch": False}

    ip, dns_err = resolve(host)
    row["ip"], row["dns_error"] = ip, dns_err
    if not ip:
        # a poisoned/broken resolver must not hide a reachable host: fall back
        # to the address the fleet measured, and say we did.
        if known_ip:
            row["ip"] = known_ip
            row["note"] = (note + " (dns failed, used known ip)").strip()
        else:
            return row
    elif known_ip and ip != known_ip:
        # not an error by itself (Rubika rotates nodes), but worth seeing: a
        # wildly different address can mean DNS interception.
        row["ip_mismatch"] = True

    t = time.time()
    try:
        s = socket.create_connection((row["ip"], port), timeout=timeout)
    except Exception as e:  # noqa: BLE001
        row["tcp_ms"] = int((time.time() - t) * 1000)
        row["tcp_error"] = type(e).__name__
        return row
    row["tcp_ok"] = True
    row["tcp_ms"] = int((time.time() - t) * 1000)

    if port != 443:
        try:
            s.close()
        except Exception:  # noqa: BLE001
            pass
        return row

    try:
        ctx = ssl.create_default_context()
        c = ctx.wrap_socket(s, server_hostname=host)
        row["tls_ok"] = True
        row["tls_version"] = c.version() or ""
        try:
            c.close()
        except Exception:  # noqa: BLE001
            pass
    except Exception as e:  # noqa: BLE001
        row["tls_ok"] = False
        row["tls_error"] = type(e).__name__
        try:
            s.close()
        except Exception:  # noqa: BLE001
            pass
    return row


def my_public_ip(timeout: float = 5.0) -> str:
    """Best effort, stdlib only: ask a couple of plain-text echo services.
    Silent on failure — this is a nice-to-have, never a reason to fail."""
    import urllib.request
    for url in ("https://api.ipify.org", "https://ifconfig.me/ip",
                "https://icanhazip.com"):
        try:
            with urllib.request.urlopen(url, timeout=timeout) as r:
                ip = r.read(64).decode(errors="replace").strip()
            if ip and len(ip) <= 45:
                return ip
        except Exception:  # noqa: BLE001
            continue
    return ""


# --------------------------------------------------------------------------- #
# Output
# --------------------------------------------------------------------------- #
LINE = "=" * 63
THIN = "-" * 63


def _fmt(row: dict) -> str:
    label = f"{row['host']}:{row['port']}"
    ip = row["ip"] or "-"
    if not row["ip"]:
        tail = f"DNS FAIL {row['dns_error']}"
    elif not row["tcp_ok"]:
        tail = f"TCP FAIL {row['tcp_error']} after {row['tcp_ms']}ms"
    else:
        tail = f"TCP ok {row['tcp_ms']}ms"
        if row["tls_ok"] is True:
            tail += f"   TLS ok {row['tls_version']}"
        elif row["tls_ok"] is False:
            tail += f"   TLS FAIL {row['tls_error']}"
    extra = []
    if row.get("ip_mismatch"):
        extra.append("ip != the one the fleet saw")
    if row.get("note"):
        extra.append(row["note"])
    return (f"   {label:<34} {ip:<16} {tail}"
            + (f"   {' · '.join(extra)}" if extra else ""))


def run(timeout: float, out_json: str) -> int:
    host_name = socket.gethostname()
    print(f"\n{LINE}\n RUBIKA REACHABILITY   host={host_name}")
    pub = my_public_ip()
    if pub:
        print(f" public ip = {pub}")
    print(f" tcp timeout = {timeout}s   (read-only: TCP/TLS only)")
    print(LINE)

    results = []
    for group in (G_CONTROL, G_IRAN, G_RUBIKA):
        print(f"\n {group}")
        for g, host, port, known, note in TARGETS:
            if g != group:
                continue
            row = probe_one(g, host, port, known, note, timeout)
            results.append(row)
            print(_fmt(row))

    s = summarise(results)
    print(f"\n{THIN}\n VERDICT\n{THIN}")
    if local_interception(results):
        print(" ⚠ EVERY tcp connect answered in under"
              f" {IMPLAUSIBLE_MS}ms, including hosts in Iran.")
        print("   That is physically impossible: something LOCAL (a transparent")
        print("   proxy / egress interceptor) is terminating the connections.")
        print("   TCP results from this box mean nothing — only the TLS column")
        print("   does, and it is what the verdict below is based on.")
        print(THIN)
    print(f" internet         : {'OK' if s['internet_ok'] else 'DEAD'}")
    print(f" iran reachable   : {'OK' if s['iran_ok'] else 'DEAD'}")
    print(f" rubika reachable : {'OK' if s['rubika_ok'] else 'DEAD'}")
    print("\n (reachable = a completed TLS handshake on 443, not a bare TCP"
          " accept)")
    print(f"\n => {s['verdict']}")
    for line in advice(s["verdict"]):
        print(f"    {line}")
    print()

    if out_json:
        try:
            with open(out_json, "w", encoding="utf-8") as f:
                json.dump({"host": host_name, "public_ip": pub,
                           "summary": s, "results": results}, f,
                          ensure_ascii=False, indent=1)
            print(f" full result written to {out_json}\n")
        except Exception as e:  # noqa: BLE001
            print(f" could not write {out_json}: {e}\n")
    return 0 if s["verdict"] == V_USABLE else 1


# --------------------------------------------------------------------------- #
# Offline selftest — no network at all
# --------------------------------------------------------------------------- #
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

    # ---- every verdict branch ----------------------------------------- #
    eq(verdict(internet_ok=True, iran_ok=True, rubika_ok=True),
       V_USABLE, "rubika answers -> usable")
    eq(verdict(internet_ok=True, iran_ok=True, rubika_ok=False),
       V_RUBIKA_BLOCKS, "iran ok but rubika dead -> rubika blocks this ip")
    eq(verdict(internet_ok=True, iran_ok=False, rubika_ok=False),
       V_ROUTE_FILTERED, "nothing in iran answers -> route filtered")
    eq(verdict(internet_ok=False, iran_ok=False, rubika_ok=False),
       V_NO_INTERNET, "no internet -> no verdict about rubika")
    # the ordering trap: a dead box where rubika somehow 'answers' must still
    # report NO_INTERNET rather than USABLE.
    eq(verdict(internet_ok=False, iran_ok=True, rubika_ok=True),
       V_NO_INTERNET, "no internet wins over every other signal")
    for v in (V_USABLE, V_RUBIKA_BLOCKS, V_ROUTE_FILTERED, V_NO_INTERNET):
        ok(advice(v), f"{v} carries advice")

    # ---- a bare TCP accept is NOT reachability ------------------------- #
    def _row(group, *, port=443, tcp=True, ms=80, tls=True):
        return {"group": group, "port": port, "tcp_ok": tcp, "tcp_ms": ms,
                "tls_ok": tls}

    ok(row_reachable(_row(G_RUBIKA)), "tcp + tls on 443 is reachable")
    ok(not row_reachable(_row(G_RUBIKA, tls=False)),
       "tcp ok but TLS FAILED on 443 is NOT reachable")
    ok(not row_reachable(_row(G_RUBIKA, tls=None)),
       "tcp ok and TLS never attempted is NOT reachable")
    ok(not row_reachable(_row(G_RUBIKA, tcp=False, tls=None)),
       "no tcp is not reachable")
    ok(row_reachable(_row(G_RUBIKA, port=80, ms=80, tls=None)),
       "on port 80 a real-latency tcp accept is the only signal there is")
    ok(not row_reachable(_row(G_RUBIKA, port=80, ms=0, tls=None)),
       "a 0ms accept to a foreign host is local, not reachability")

    # ---- THE sandbox sample: every tcp instantly ok, every tls dead ---- #
    # Measured for real while writing this file. Reading tcp_ok as
    # reachability reported USABLE when nothing at all was reachable.
    intercepted = [_row(G_CONTROL, ms=0, tls=False),
                   _row(G_IRAN, ms=0, tls=False),
                   _row(G_RUBIKA, ms=0, tls=False),
                   _row(G_RUBIKA, port=80, ms=0, tls=None)]
    ok(local_interception(intercepted),
       "an all-0ms result is detected as local interception")
    eq(summarise(intercepted)["verdict"], V_NO_INTERNET,
       "and it reports NO_INTERNET instead of a false USABLE")

    # ---- the real fleet measurement must reproduce the real verdict ---- #
    fleet = [
        _row(G_CONTROL, ms=14),                               # internet fine
        _row(G_IRAN, tcp=False, tls=None),                    # iran dead
        _row(G_RUBIKA, tcp=False, tls=None),                  # rubika dead
        _row(G_RUBIKA, port=80, tcp=False, tls=None),
    ]
    s = summarise(fleet)
    eq(s["verdict"], V_ROUTE_FILTERED,
       "the 2026-12-10 fleet data reproduces ROUTE_TO_IRAN_FILTERED")
    ok(s["internet_ok"] and not s["iran_ok"] and not s["rubika_ok"],
       "and its three inputs are read correctly")
    ok(not local_interception(fleet),
       "a genuine result is not mistaken for interception")

    # one host answering is enough for a group
    eq(group_ok([_row(G_RUBIKA, tls=False), _row(G_RUBIKA)], G_RUBIKA), True,
       "one reachable host makes the group reachable")
    eq(group_ok([], G_RUBIKA), False, "an empty group is not reachable")
    eq(group_ok([_row(G_IRAN)], G_RUBIKA), False,
       "groups do not leak into each other")

    # ---- the target table itself --------------------------------------- #
    groups = {g for g, *_ in TARGETS}
    eq(groups, {G_CONTROL, G_IRAN, G_RUBIKA}, "all three groups are present")
    hosts = [h for g, h, *_ in TARGETS if g == G_RUBIKA]
    ok("getdcmess.iranlms.ir" in hosts,
       "the getDCs host rubpy actually calls is probed")
    ok(any(p == 80 for g, h, p, *_ in TARGETS if g == G_RUBIKA),
       "port 80 is probed too, so per-port filtering is visible")
    for g, h, p, ip, _n in TARGETS:
        ok(isinstance(p, int) and 0 < p < 65536, f"{h}: sane port")
        ok(ip == "" or ip.count(".") == 3, f"{h}: known ip is an IPv4 or empty")

    # ---- row formatting never crashes on a half-filled row ------------- #
    for row in (
        {"group": G_RUBIKA, "host": "h", "port": 443, "note": "", "ip": "",
         "dns_error": "gaierror", "tcp_ok": False, "tcp_ms": -1,
         "tcp_error": "", "tls_ok": None, "tls_error": "", "tls_version": ""},
        {"group": G_RUBIKA, "host": "h", "port": 443, "note": "n",
         "ip": "1.2.3.4", "dns_error": "", "tcp_ok": True, "tcp_ms": 12,
         "tcp_error": "", "tls_ok": False, "tls_error": "SSLError",
         "tls_version": "", "ip_mismatch": True},
    ):
        try:
            ok(bool(_fmt(row)), "a partial row still renders")
        except Exception as e:  # noqa: BLE001
            ok(False, f"_fmt crashed on a partial row: {e}")

    # ---- safety: this file must not be able to act on anything --------- #
    import ast
    with open(os.path.abspath(__file__), encoding="utf-8") as fh:
        src = fh.read()
    tree = ast.parse(src)
    names = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Call):
            f = n.func
            names.add(f.attr if isinstance(f, ast.Attribute)
                      else getattr(f, "id", ""))
    # "run" is deliberately NOT in this list: this module defines its own
    # run(), so forbidding the name made the guard fail on itself.
    for forbidden in ("sendall", "system", "Popen", "remove", "unlink",
                      "rmtree", "execv", "connect_ready", "start_login",
                      "send_message", "add_account"):
        ok(forbidden not in names,
           f"the probe never calls {forbidden}() — it only connects")
    # the guard must be able to fire
    ok("system" in {
        (n.func.attr if isinstance(n.func, ast.Attribute)
         else getattr(n.func, "id", ""))
        for n in ast.walk(ast.parse("os.system('x')"))
        if isinstance(n, ast.Call)}, "the forbidden-call guard is not hollow")

    print(f"\n  ==== {passed} passed, {failed} failed ====\n")
    return 1 if failed else 0


def main() -> int:
    ap = argparse.ArgumentParser(
        description="can this server reach Rubika? (read-only)")
    ap.add_argument("--timeout", type=float, default=8.0,
                    help="per-connection timeout in seconds (default 8)")
    ap.add_argument("--json", metavar="FILE", default="",
                    help="also write the raw result as JSON")
    ap.add_argument("--selftest", action="store_true",
                    help="offline: no network at all")
    a = ap.parse_args()
    if a.selftest:
        return selftest()
    return run(a.timeout, a.json)


if __name__ == "__main__":
    sys.exit(main())
