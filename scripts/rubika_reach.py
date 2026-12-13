#!/usr/bin/env python3
"""
📡 rubika_reach.py — can THIS server reach Rubika?
===================================================

STANDALONE. Pure standard library, ONE file, no pip, no venv, no project.
Copy it to a bare box and run it with plain `python3`. Read-only: it opens
TCP/TLS connections and nothing else.

Use it before trusting a server as a new master, or as a worker.

WHY IT EXISTS
-------------
On 2026-12-10 the whole fleet stopped working. rubpy failed on its FIRST
network call, before a line of project code ran:

    rubpy/network.py:156  in get_dcs
    TimeoutError
    Failed to retrieve Data Centers (attempt 1/5 ... 4/5)

Measured from the master and all three workers:

    getdcmess.iranlms.ir       5.106.6.45    TCP FAIL TimeoutError after 8006ms
    m.rubika.ir                5.106.10.78   TCP FAIL TimeoutError after 8008ms
    upmessenger490.iranlms.ir  5.106.23.18   TCP FAIL TimeoutError after 8008ms

DNS resolved to the correct Iranian addresses; TCP 443 never connected. No
code change can fix that, so a server has to be measured before it is trusted.

WHAT IT PROBES
--------------
Only Rubika, plus ONE control line. The control exists for a single reason: on
a box with no outbound network at all, "Rubika is unreachable" and "nothing is
reachable" look identical, and that distinction changes what you do next.

  getdcmess.iranlms.ir:443     the host rubpy's get_dcs() calls — decisive
  m.rubika.ir:443              rubpy's other host
  upmessenger490.iranlms.ir    config.HEALTH_URL
  getdcmess.iranlms.ir:80      same host, plain port: is the filtering per-port?

The hosts are not guesswork: the first two are the only hosts in rubpy's
network.py, the third is config.HEALTH_URL. The addresses the fleet measured
are hard-coded as a DNS fallback, so a broken or poisoned resolver on a fresh
box still gets a real answer.

A COMPLETED TLS HANDSHAKE IS THE SIGNAL, NOT A TCP ACCEPT
---------------------------------------------------------
Measured twice while writing this:

  * an environment with a transparent egress proxy accepted TCP to every host,
    Iranian ones included, in 0ms and then failed every TLS handshake. Reading
    tcp_ok as reachability reported USABLE when nothing was reachable.
  * a real server completed a genuine TLSv1.3 handshake to a CDN edge in 4ms.
    The first version vetoed that on latency and called it "answered locally".

So: on 443 the handshake decides, and nothing overrides it — a middlebox
cannot complete it without its own certificate. Latency is consulted only on
port 80, where there is no handshake to rely on.

Usage
-----
    python3 rubika_reach.py
    python3 rubika_reach.py --timeout 12 --json out.json
    python3 rubika_reach.py --selftest      # offline, no network at all
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import ssl
import sys
import time

G_CONTROL = "control"
G_RUBIKA = "rubika"

# (group, host, port, known_ip_or_empty, note)
TARGETS = [
    (G_CONTROL, "cloudflare.com", 443, "", "only here to prove the box has internet"),
    (G_RUBIKA, "getdcmess.iranlms.ir", 443, "5.106.6.45", "<- rubpy get_dcs"),
    (G_RUBIKA, "m.rubika.ir", 443, "5.106.10.78", ""),
    (G_RUBIKA, "upmessenger490.iranlms.ir", 443, "5.106.23.18", "HEALTH_URL"),
    (G_RUBIKA, "getdcmess.iranlms.ir", 80, "5.106.6.45", "same host, port 80"),
]

# A TCP accept faster than this cannot have crossed a border. Only used where
# there is no TLS handshake to rely on.
IMPLAUSIBLE_MS = 5

V_USABLE = "USABLE"
V_RUBIKA_DEAD = "RUBIKA_UNREACHABLE"
V_NO_INTERNET = "NO_INTERNET"

_ADVICE = {
    V_USABLE: [
        "Rubika answers from here. This server can run the panel.",
    ],
    V_RUBIKA_DEAD: [
        "The box has internet but Rubika does not answer. Either Rubika",
        "refuses this address or the route to it is filtered - from one box",
        "those two cannot be told apart, and the action is the same: this",
        "server is NOT usable. Try a different range, or put the worker",
        "inside Iran (scripts/iran_tunnel.sh - the Iran box dials OUT to the",
        "master, which is the direction that still works).",
    ],
    V_NO_INTERNET: [
        "No outbound network from this box, so nothing about Rubika can be",
        "concluded. Fix the network/DNS first and re-run.",
    ],
}


# --------------------------------------------------------------------------- #
# Pure logic (so --selftest proves every branch with no network)
# --------------------------------------------------------------------------- #
def row_reachable(row: dict) -> bool:
    """Did this target prove END-TO-END reachability?"""
    if not row.get("tcp_ok"):
        return False
    if int(row.get("port") or 0) == 443:
        return row.get("tls_ok") is True
    return int(row.get("tcp_ms", -1)) >= IMPLAUSIBLE_MS


def group_ok(results: list, group: str) -> bool:
    return any(row_reachable(r) for r in results if r.get("group") == group)


def local_interception(results: list) -> bool:
    """Something LOCAL terminating connections: fast TCP accepts whose TLS then
    fails, and not one completed handshake anywhere. A completed handshake
    disproves interception, and a fast accept on its own is just a near CDN."""
    suspect = [r for r in results
               if r.get("tcp_ok") and int(r.get("port") or 0) == 443
               and int(r.get("tcp_ms", 999)) < IMPLAUSIBLE_MS
               and r.get("tls_ok") is not True]
    return len(suspect) >= 2 and not any(r.get("tls_ok") is True
                                         for r in results)


def verdict(*, internet_ok: bool, rubika_ok: bool) -> str:
    if rubika_ok:
        return V_USABLE
    return V_RUBIKA_DEAD if internet_ok else V_NO_INTERNET


def advice(v: str) -> list:
    return list(_ADVICE.get(v, []))


def summarise(results: list) -> dict:
    internet = group_ok(results, G_CONTROL)
    rubika = group_ok(results, G_RUBIKA)
    return {"internet_ok": internet, "rubika_ok": rubika,
            "intercepted": local_interception(results),
            "verdict": verdict(internet_ok=internet, rubika_ok=rubika)}


# --------------------------------------------------------------------------- #
# Probing
# --------------------------------------------------------------------------- #
def probe_one(group: str, host: str, port: int, known_ip: str, note: str,
              timeout: float) -> dict:
    row = {"group": group, "host": host, "port": port, "note": note,
           "ip": "", "dns_error": "", "tcp_ok": False, "tcp_ms": -1,
           "tcp_error": "", "tls_ok": None, "tls_error": "", "tls_version": ""}
    try:
        row["ip"] = socket.gethostbyname(host)
    except Exception as e:  # noqa: BLE001
        row["dns_error"] = type(e).__name__
        if known_ip:
            row["ip"] = known_ip
            row["note"] = (note + " (dns failed, used the known ip)").strip()
        else:
            return row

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
        c = ssl.create_default_context().wrap_socket(s, server_hostname=host)
        row["tls_ok"] = True
        row["tls_version"] = c.version() or ""
        c.close()
    except Exception as e:  # noqa: BLE001
        row["tls_ok"] = False
        row["tls_error"] = type(e).__name__
        try:
            s.close()
        except Exception:  # noqa: BLE001
            pass
    return row


# --------------------------------------------------------------------------- #
# Output
# --------------------------------------------------------------------------- #
LINE = "=" * 62
THIN = "-" * 62


def fmt(row: dict) -> str:
    if not row["ip"]:
        tail = f"DNS FAIL {row['dns_error']}"
    elif not row["tcp_ok"]:
        tail = f"TCP FAIL {row['tcp_error']} after {row['tcp_ms']}ms"
    else:
        tail = f"TCP {row['tcp_ms']:>4}ms"
        if row["tls_ok"] is True:
            tail += f"  TLS ok {row['tls_version']}"
        elif row["tls_ok"] is False:
            tail += f"  TLS FAIL {row['tls_error']}"
    label = f"{row['host']}:{row['port']}"
    return (f" {row['group']:<8} {label:<30} {row['ip'] or '-':<15} {tail}"
            + (f"   {row['note']}" if row["note"] else ""))


def run(timeout: float, out_json: str) -> int:
    print(f"\n{LINE}\n RUBIKA REACHABILITY   host={socket.gethostname()}")
    print(f" timeout={timeout}s   read-only: TCP/TLS only\n{LINE}")
    results = []
    for g, host, port, known, note in TARGETS:
        row = probe_one(g, host, port, known, note, timeout)
        results.append(row)
        print(fmt(row))

    s = summarise(results)
    print(f"\n{THIN}")
    if s["intercepted"]:
        print(" WARNING: fast TCP accepts with no handshake anywhere - something")
        print("          LOCAL is terminating connections. TCP means nothing here.")
        print(THIN)
    print(f" internet : {'OK' if s['internet_ok'] else 'DEAD'}")
    print(f" RUBIKA   : {'OK' if s['rubika_ok'] else 'DEAD'}")
    print(" (reachable = a completed TLS handshake, not a bare TCP accept)")
    print(f"\n => {s['verdict']}")
    for line in advice(s["verdict"]):
        print(f"    {line}")
    print()

    if out_json:
        try:
            with open(out_json, "w", encoding="utf-8") as f:
                json.dump({"summary": s, "results": results}, f,
                          ensure_ascii=False, indent=1)
            print(f" written to {out_json}\n")
        except Exception as e:  # noqa: BLE001
            print(f" could not write {out_json}: {e}\n")
    return 0 if s["verdict"] == V_USABLE else 1


# --------------------------------------------------------------------------- #
# Offline selftest
# --------------------------------------------------------------------------- #
def selftest() -> int:
    passed = failed = 0

    def ok(cond, msg):
        nonlocal passed, failed
        if cond:
            passed += 1
        else:
            failed += 1
            print(f"  x FAIL: {msg}")

    def eq(a, b, msg):
        ok(a == b, f"{msg} (got {a!r}, want {b!r})")

    def row(group, *, port=443, tcp=True, ms=80, tls=True):
        return {"group": group, "port": port, "tcp_ok": tcp, "tcp_ms": ms,
                "tls_ok": tls}

    # ---- verdicts ------------------------------------------------------ #
    eq(verdict(internet_ok=True, rubika_ok=True), V_USABLE, "rubika ok")
    eq(verdict(internet_ok=True, rubika_ok=False), V_RUBIKA_DEAD,
       "internet ok but rubika dead")
    eq(verdict(internet_ok=False, rubika_ok=False), V_NO_INTERNET,
       "no internet -> no conclusion about rubika")
    for v in (V_USABLE, V_RUBIKA_DEAD, V_NO_INTERNET):
        ok(advice(v), f"{v} carries advice")

    # ---- a TCP accept is not reachability ------------------------------ #
    ok(row_reachable(row(G_RUBIKA)), "tcp + tls on 443 is reachable")
    ok(not row_reachable(row(G_RUBIKA, tls=False)),
       "tcp ok but TLS FAILED is NOT reachable")
    ok(not row_reachable(row(G_RUBIKA, tls=None)),
       "tcp ok with no TLS attempt is NOT reachable")
    ok(not row_reachable(row(G_RUBIKA, tcp=False, tls=None)),
       "no tcp is not reachable")
    # the 4ms CDN sample: a real handshake is never vetoed on latency
    ok(row_reachable(row(G_CONTROL, ms=4, tls=True)),
       "a completed TLSv1.3 handshake at 4ms IS reachable (the CDN-edge case)")
    ok(row_reachable(row(G_RUBIKA, port=80, ms=80, tls=None)),
       "on port 80 a real-latency accept is the only signal there is")
    ok(not row_reachable(row(G_RUBIKA, port=80, ms=0, tls=None)),
       "a 0ms accept on port 80 is local, not reachability")

    # ---- the transparent-proxy sample --------------------------------- #
    intercepted = [row(G_CONTROL, ms=0, tls=False),
                   row(G_RUBIKA, ms=0, tls=False),
                   row(G_RUBIKA, ms=0, tls=False)]
    ok(local_interception(intercepted), "all-0ms, no handshake -> intercepted")
    eq(summarise(intercepted)["verdict"], V_NO_INTERNET,
       "and it is NOT reported as USABLE")
    # one real handshake disproves interception
    ok(not local_interception(intercepted + [row(G_CONTROL, ms=4, tls=True)]),
       "a single completed handshake disproves interception")

    # ---- the real 2026-12-10 measurement ------------------------------- #
    fleet = [row(G_CONTROL, ms=4, tls=True),
             row(G_RUBIKA, tcp=False, tls=None),
             row(G_RUBIKA, tcp=False, tls=None),
             row(G_RUBIKA, port=80, tcp=False, tls=None)]
    s = summarise(fleet)
    eq(s["verdict"], V_RUBIKA_DEAD,
       "the real fleet data reports RUBIKA_UNREACHABLE, not NO_INTERNET")
    ok(s["internet_ok"] and not s["rubika_ok"], "its inputs are read right")
    ok(not s["intercepted"], "a genuine result is not called interception")

    eq(group_ok([], G_RUBIKA), False, "an empty group is not reachable")
    eq(group_ok([row(G_CONTROL)], G_RUBIKA), False, "groups do not leak")
    eq(group_ok([row(G_RUBIKA, tls=False), row(G_RUBIKA)], G_RUBIKA), True,
       "one reachable host is enough")

    # ---- the target table ---------------------------------------------- #
    rub = [h for g, h, *_ in TARGETS if g == G_RUBIKA]
    ok("getdcmess.iranlms.ir" in rub, "the getDCs host rubpy calls is probed")
    ok(any(p == 80 for g, h, p, *_ in TARGETS if g == G_RUBIKA),
       "port 80 is probed too, so per-port filtering is visible")
    ok(not any(h in ("digikala.com", "aparat.com") for _g, h, *_ in TARGETS),
       "the CDN-fronted 'Iran control' hosts are gone - they proved nothing")
    for g, h, p, ip, _n in TARGETS:
        ok(isinstance(p, int) and 0 < p < 65536, f"{h}: sane port")
        ok(ip == "" or ip.count(".") == 3, f"{h}: known ip is IPv4 or empty")

    # ---- formatting never crashes on a partial row --------------------- #
    for r in ({"group": G_RUBIKA, "host": "h", "port": 443, "note": "",
               "ip": "", "dns_error": "gaierror", "tcp_ok": False,
               "tcp_ms": -1, "tcp_error": "", "tls_ok": None,
               "tls_error": "", "tls_version": ""},
              {"group": G_RUBIKA, "host": "h", "port": 443, "note": "n",
               "ip": "1.2.3.4", "dns_error": "", "tcp_ok": True, "tcp_ms": 12,
               "tcp_error": "", "tls_ok": False, "tls_error": "SSLError",
               "tls_version": ""}):
        try:
            ok(bool(fmt(r)), "a partial row still renders")
        except Exception as e:  # noqa: BLE001
            ok(False, f"fmt crashed: {e}")

    # ---- safety guard --------------------------------------------------- #
    import ast
    with open(os.path.abspath(__file__), encoding="utf-8") as fh:
        tree = ast.parse(fh.read())
    names = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Call):
            f = n.func
            names.add(f.attr if isinstance(f, ast.Attribute)
                      else getattr(f, "id", ""))
    for forbidden in ("sendall", "system", "Popen", "remove", "unlink",
                      "rmtree", "execv", "start_login", "send_message"):
        ok(forbidden not in names, f"the probe never calls {forbidden}()")
    ok("system" in {(n.func.attr if isinstance(n.func, ast.Attribute)
                     else getattr(n.func, "id", ""))
                    for n in ast.walk(ast.parse("os.system('x')"))
                    if isinstance(n, ast.Call)},
       "the forbidden-call guard is not hollow")

    print(f"\n  ==== {passed} passed, {failed} failed ====\n")
    return 1 if failed else 0


def main() -> int:
    ap = argparse.ArgumentParser(description="can this server reach Rubika?")
    ap.add_argument("--timeout", type=float, default=8.0)
    ap.add_argument("--json", metavar="FILE", default="")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    return selftest() if a.selftest else run(a.timeout, a.json)


if __name__ == "__main__":
    sys.exit(main())
