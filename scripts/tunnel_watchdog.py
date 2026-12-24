#!/usr/bin/env python3
import datetime, json, os, socket, sqlite3, subprocess, time, urllib.request

DB = "/opt/rubika-panel/core/data/data.db"
ENV = "/opt/rubika-panel/.env"
STATE = "/var/lib/tunnel-guardian/state.json"
PERIOD = 12
HEARTBEAT = 1800
RESTART_COOLDOWN = 180
TOK = None
CHAT = None


def load_env():
    global TOK, CHAT
    kv = {}
    for ln in open(ENV):
        if "=" in ln and not ln.strip().startswith("#"):
            k, v = ln.strip().split("=", 1)
            kv[k] = v.strip().strip(chr(34)).strip(chr(39))
    TOK = kv.get("BOT_TOKEN")
    CHAT = kv.get("LOG_GROUP_ID")


def log(msg):
    ts = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
    print(ts + " " + msg, flush=True)


def tg(text):
    if not TOK or not CHAT:
        return False
    url = "https://api.telegram.org/bot" + TOK + "/sendMessage"
    body = {"chat_id": int(CHAT), "text": text, "disable_web_page_preview": True}
    data = json.dumps(body).encode()
    for attempt in range(2):
        try:
            req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
            r = urllib.request.urlopen(req, timeout=12)
            return r.status == 200
        except Exception as e:
            log("tg send err: %s" % e)
            time.sleep(2)
    return False


def query(sql, args=()):
    try:
        c = sqlite3.connect("file:" + DB + "?mode=ro", uri=True, timeout=5)
        rows = c.execute(sql, args).fetchall()
        c.close()
        return rows
    except Exception as e:
        log("db err: %s" % e)
        return []


def tcp_ping(host, port, timeout=5):
    t0 = time.time()
    try:
        s = socket.create_connection((host, int(port)), timeout=timeout)
        s.close()
        return True, int((time.time() - t0) * 1000)
    except Exception:
        return False, -1


def http_ping(port, timeout=5):
    t0 = time.time()
    try:
        r = urllib.request.urlopen("http://127.0.0.1:%d/ping" % int(port), timeout=timeout)
        return (r.status == 200), int((time.time() - t0) * 1000)
    except Exception:
        return False, -1


def socks_ping(host, port, timeout=6):
    t0 = time.time()
    try:
        s = socket.create_connection((host, int(port)), timeout=timeout)
        s.sendall(bytes([5, 1, 0]))
        r = s.recv(2)
        s.close()
        return (len(r) == 2 and r[0] == 5), int((time.time() - t0) * 1000)
    except Exception:
        return False, -1


def unit_prop(u, p):
    out = subprocess.run(["systemctl", "show", u, "-p", p, "--value"],
                         capture_output=True, text=True, timeout=10)
    return out.stdout.strip()


def load_state():
    try:
        return json.load(open(STATE))
    except Exception:
        return {"workers": {}, "proxies": {}, "cuts": 0, "reconnects": 0, "last_hb": time.time()}


def save_state(st):
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    tmp = STATE + ".tmp"
    json.dump(st, open(tmp, "w"), indent=1)
    os.replace(tmp, STATE)


def tunnel_ports():
    try:
        return json.load(open("/run/rubika-tunnels.json"))
    except Exception:
        return {}

def _unused_probe(wid):
    code = (
        "import asyncio,sys\n"
        "for x in (core,workers,rubika,bot_app): sys.path.insert(0,/opt/rubika-panel/+x)\n"
        "sys.path.insert(0,/opt/rubika-panel)\n"
        "import core.db as db, workers.worker as W\n"
        "async def m():\n"
        "    w=dict(db.get_worker(%d))\n"
        "    w.pop(local_port,None)\n"
        "    await W.open_tunnel(w, force=True)\n"
        "    r=await W.api_call(w,GET,/ping,timeout=6)\n"
        "    print(OK if r.get(ok) else BAD)\n"
        "    await W.close_tunnel(%d)\n"
        "asyncio.run(m())\n"
    ) % (int(wid), int(wid))
    t0 = time.time()
    try:
        out = subprocess.run(["/opt/rubika-panel/venv/bin/python", "-c", code],
                             capture_output=True, text=True, timeout=25, cwd="/opt/rubika-panel")
        ok = "OK" in out.stdout
        return ok, int((time.time() - t0) * 1000)
    except Exception:
        return False, int((time.time() - t0) * 1000)


def measure_all():
    rows = query("select id, tag, ip, ssh_port, api_port, enabled, status from workers order by id")
    out = {}
    for wid, tag, ip, ssh_port, lport, en, wst in rows:
        if not en or ip in ("local", "", None):
            continue
        out[str(wid)] = {"tag": tag, "ip": ip, "ssh_port": ssh_port or 22, "lport": lport, "wst": wst}
    for k, info in out.items():
        info["tcp_ok"], info["tcp_ms"] = tcp_ping(info["ip"], info["ssh_port"])
        pm = tunnel_ports()
        lport = pm.get(str(wid))
        info["lport"] = lport
        info["http_ok"], info["http_ms"] = (http_ping(lport, timeout=5) if lport else (False, -1))
        info["tunnel_ok"] = info["tcp_ok"] and info["http_ok"]
    proxies = {}
    for pid, label, h, p, ex in query("select id, label, socks_host, socks_port, exit_ip from proxy_pack where enabled=1"):
        ok, ms = socks_ping(h, p)
        proxies[str(pid)] = {"label": label, "ok": ok, "ms": ms, "exit_ip": ex, "via": "%s:%s" % (h, p)}
    return out, proxies, unit_prop("rubika-panel", "ActiveState"), unit_prop("rubika-panel", "SubState")


def w_detail(info):
    return "port=%s | tcp=%s(%dms) | http=%s(%dms)" % (
        info["lport"], "OK" if info["tcp_ok"] else "FAIL", info["tcp_ms"],
        "OK" if info["http_ok"] else "FAIL", info["http_ms"])


def card(title, lines):
    return "%s - #tunnel_guard\n------------------------------\n%s\n------------------------------\n--| Guard : TUNNEL-GUARDIAN" % (title, lines)


def main():
    load_env()
    st = load_state()
    st.setdefault("workers", {})
    st.setdefault("proxies", {})
    fails = {}
    prox_fails = {}
    last_restart = 0.0
    log("unified guardian started")
    tg(card("START", "\n".join([
        "• State      : ACTIVE (self-healing + live log)",
        "• Tunnel chk : every %ds (ssh port + HTTP /ping)" % PERIOD,
        "• Heartbeat  : every %d min" % (HEARTBEAT // 60),
        "• Cuts so far: %d" % st.get("cuts", 0),
    ])))

    while True:
        try:
            wk, px, pact, psub = measure_all()
            now = time.time()
            for wid, info in wk.items():
                tag = info["tag"]
                wst = st["workers"].get(wid, {"up": True})
                fails[wid] = 0 if info["tunnel_ok"] else fails.get(wid, 0) + 1
                # State machine per worker: only report cuts/reconnects on real transitions
                # Skip round while port file is being rewritten during a rebuild.
                if not info.get("lport") and fails[wid] < 2:
                    continue
                cur_up = wst.get("up", True)
                if cur_up:
                    if fails[wid] >= 2 and pact == "active" and psub == "running":
                        st["cuts"] = st.get("cuts", 0) + 1
                        st["workers"][wid] = {"up": False, "down_since": now}
                        tg(card("DOWN", "\n".join([
                            "• Event     : DISCONNECTED",
                            "• Worker    : %s (#%s)" % (tag, wid),
                            "• IP        : %s" % info["ip"],
                            "• Tunnel    : %s" % w_detail(info),
                            "• Panel     : %s/%s" % (pact, psub),
                            "• Action    : auto-healing via supervisor",
                        ])))
                        log("CUT worker %s (%s) %s" % (wid, tag, w_detail(info)))
                else:
                    if info["tunnel_ok"]:
                        dt = int(now - wst.get("down_since", now))
                        st["reconnects"] = st.get("reconnects", 0) + 1
                        st["workers"][wid] = {"up": True}
                        tg(card("UP", "\n".join([
                            "• Event      : RECONNECTED",
                            "• Worker     : %s (#%s)" % (tag, wid),
                            "• IP         : %s" % info["ip"],
                            "• Downtime   : %ds" % dt,
                            "• Tunnel now : %s" % w_detail(info),
                        ])))
                        log("UP worker %s downtime=%ds" % (wid, dt))

            # proxy status + transitions
            pnotes = []
            for pid, pr in px.items():
                pst = st["proxies"].get(pid, {"ok": pr["ok"]})
                prox_fails[pid] = 0 if pr["ok"] else prox_fails.get(pid, 0) + 1
                if pst.get("ok") and prox_fails[pid] >= 2:
                    st["proxies"][pid] = {"ok": False}
                    tg(card("PROXY", "\n".join([
                        "• Proxy   : %s (%s)" % (pr["label"], pr["via"]),
                        "• Status  : DOWN",
                        "• Socks   : timeout/refused",
                    ])))
                elif (not pst.get("ok")) and pr["ok"]:
                    st["proxies"][pid] = {"ok": True}
                    tg(card("PROXY", "\n".join([
                        "• Proxy  : %s (%s)" % (pr["label"], pr["via"]),
                        "• Status : UP again (%dms)" % pr["ms"],
                    ])))
                st["proxies"][pid] = {"ok": pr["ok"]}
                pnotes.append("%s:%s(%dms)" % (pr["label"], "UP" if pr["ok"] else "DOWN", pr["ms"]))

            # heartbeat status card
            if now - st.get("last_hb", 0) >= HEARTBEAT:
                st["last_hb"] = now
                lines = [
                    "• Guard      : ALIVE (%s UTC)" % time.strftime("%H:%M:%S", time.gmtime()),
                    "• Cuts total : %d (reconnects %d)" % (st.get("cuts", 0), st.get("reconnects", 0)),
                    "• Panel      : %s/%s" % (pact, psub),
                ]
                for wid, info in wk.items():
                    lines.append("• %s: %s | %s" % (info["tag"], "UP" if info["tunnel_ok"] else "DOWN", w_detail(info)))
                lines.append("• Proxies    : %s" % (", ".join(pnotes) if pnotes else "none"))
                tg(card("STATUS", "\n".join(lines)))
            save_state(st)
            log("tick up=" + ",".join(k + ":" + str(v["tunnel_ok"]) for k, v in wk.items()) + " proxies=" + str(len(px)) + " pnotes=" + ",".join(pnotes))
        except Exception as e:
            log("loop err: %s" % e)
        time.sleep(PERIOD)


if __name__ == "__main__":
    main()
