#!/usr/bin/env python3
import datetime, json, os, socket, sqlite3, subprocess, time, urllib.request

DB = "/opt/rubika-panel/core/data/data.db"
ENV = "/opt/rubika-panel/.env"
STATE = "/var/lib/tunnel-guardian/state.json"
PERIOD = 12
HEARTBEAT = 1800
START_TS = time.time()
TICKS = 0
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
    for _ in range(2):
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


def table_exists(name):
    return bool(query("select 1 from sqlite_master where type=\"table\" and name=?", (name,)))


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


def measure_all():
    rows = query("select id, tag, ip, ssh_port, api_port, enabled, status from workers order by id")
    out = {}
    for wid, tag, ip, ssh_port, lport, en, wst in rows:
        if not en or ip in ("local", "", None):
            continue
        out[str(wid)] = {"tag": tag, "ip": ip, "ssh_port": ssh_port or 22, "lport": None, "wst": wst}
    # FIX #1 & #11: read port map ONCE, and look up by THIS worker key wid_s (not leaked wid)
    pm = tunnel_ports()
    for wid_s, info in out.items():
        info["tcp_ok"], info["tcp_ms"] = tcp_ping(info["ip"], info["ssh_port"])
        lport = pm.get(wid_s)
        info["lport"] = lport
        info["http_ok"], info["http_ms"] = (
            http_ping(lport, timeout=5) if lport else (False, -1))
        info["tunnel_ok"] = info["tcp_ok"] and info["http_ok"]
    proxies = {}
    # FIX #3: guard table lookup so a missing proxy_pack never spams db err
    if table_exists("proxy_pack"):
        for pid, label, h, p, ex in query("select id, label, socks_host, socks_port, exit_ip from proxy_pack where enabled=1"):
            ok, ms = socks_ping(h, p)
            proxies[str(pid)] = {"label": label, "ok": ok, "ms": ms, "exit_ip": ex, "via": "%s:%s" % (h, p)}
    return out, proxies, unit_prop("rubika-panel", "ActiveState"), unit_prop("rubika-panel", "SubState")


LINE = "-------------------------------"
FOOTER = "--| Guard : TUNNEL-GUARDIAN"

def panel_card(tag, rows, footer=FOOTER):
    out = "| " + tag + "\n" + LINE + "\n" + "\n".join(rows) + "\n" + LINE
    if footer:
        out += "\n" + footer
    return out

def w_detail(info):
    return "port=%s | tcp=%s(%dms) | http=%s(%dms)" % (
        info.get("lport") or "-",
        "OK" if info["tcp_ok"] else "FAIL", info["tcp_ms"],
        "OK" if info["http_ok"] else "FAIL", info["http_ms"])

def short_cause(info):
    if not info["tcp_ok"]:
        return "SSH port unreachable (server/network down)"
    if not info.get("lport"):
        return "Tunnel port closed / rebuilding"
    return "Half-open SSH link (HTTP /ping timeout)"

def fmt_dur(sec):
    sec = max(0, int(sec))
    m, s = divmod(sec, 60)
    return "%dm %02ds" % (m, s) if m else "%ds" % s

def proxy_summary(px):
    if not px:
        return "none active"
    return ", ".join("%s:%s(%dms)" % (p["label"], "UP" if p["ok"] else "DOWN", p["ms"]) for p in px.values())
def status_rows(st, wk, px, pact, psub):
    up = time.time() - START_TS
    rows = [
        "• Guard uptime : %s" % fmt_dur(up),
        "• Panel        : %s/%s" % (pact, psub),
        "• Total cuts   : %d (reconnected %d)" % (st.get("cuts", 0), st.get("reconnects", 0)),
    ]
    for wid, info in wk.items():
        rows.append("• Worker       : %s — %s (%s)" % (info["tag"], "UP" if info["tunnel_ok"] else "DOWN", info["ip"]))
        rows.append("•   Detail      : %s" % w_detail(info))
    rows.append("• Proxies       : %s" % proxy_summary(px))
    return rows

def main():
    load_env()
    st = load_state()
    st.setdefault("workers", {})
    st.setdefault("proxies", {})
    fails = {}
    first_fail_ts = {}
    prox_fails = {}
    pact = unit_prop("rubika-panel", "ActiveState")
    psub = unit_prop("rubika-panel", "SubState")
    log("unified guardian started (clean panel_card format)")
    tg(panel_card("🛡 - #tunnel_guard", [
        "• State      : ACTIVE (self-healing + live log)",
        "• Panel      : %s/%s" % (pact, psub),
        "• Tunnel chk : every %ds (ssh tcp + HTTP /ping)" % PERIOD,
        "• Heartbeat  : every %d min" % (HEARTBEAT // 60),
        "• Total cuts : %d (reconnected %d)" % (st.get("cuts", 0), st.get("reconnects", 0)),
        "• Proxies    : checked every %ds" % PERIOD,
    ]))
    while True:
        try:
            wk, px, pact, psub = measure_all()
            now = time.time()
            for wid, info in wk.items():
                tag = info["tag"]
                wst = st["workers"].get(wid, {"up": True})
                if info["tunnel_ok"]:
                    fails[wid] = 0
                else:
                    fails[wid] = fails.get(wid, 0) + 1
                    if wid not in first_fail_ts:
                        first_fail_ts[wid] = now
                cur_up = wst.get("up", True)

                if not info.get("lport") and fails[wid] < 2:
                    continue

                if cur_up and fails[wid] >= 2 and pact == "active" and psub == "running":
                    st["cuts"] = st.get("cuts", 0) + 1
                    ft = first_fail_ts.get(wid, now)
                    st["workers"][wid] = {"up": False, "down_since": ft}
                    tg(panel_card("🔴 - #tunnel_guard", [
                        "• Status     : DISCONNECTED",
                        "• Worker     : %s (#%s)" % (tag, wid),
                        "• Server IP  : %s" % info["ip"],
                        "• Tunnel     : %s" % w_detail(info),
                        "• Probe fails: %d in a row" % fails[wid],
                        "• Cause      : %s" % short_cause(info),
                        "• Cut count  : %d (reconnected so far: %d)" % (st["cuts"], st.get("reconnects", 0)),
                        "• Panel      : %s/%s" % (pact, psub),
                        "• Action     : auto-heal running (no blind restart)",
                    ]))
                    log("CUT worker %s (%s) %s" % (wid, tag, w_detail(info)))
                elif (not cur_up) and info["tunnel_ok"]:
                    ft = wst.get("down_since", now)
                    dt = int(now - ft)
                    st["reconnects"] = st.get("reconnects", 0) + 1
                    first_fail_ts.pop(wid, None)
                    st["workers"][wid] = {"up": True}
                    tg(panel_card("🟢 - #tunnel_guard", [
                        "• Status     : RECONNECTED",
                        "• Worker     : %s (#%s)" % (tag, wid),
                        "• Server IP  : %s" % info["ip"],
                        "• Downtime   : %s (%ds)" % (fmt_dur(dt), dt),
                        "• Tunnel now : 127.0.0.1:%s" % info["lport"],
                        "• Probe now  : tcp=%dms | http=%dms" % (info["tcp_ms"], info["http_ms"]),
                        "• Heal count : %d (total cuts: %d)" % (st["reconnects"], st.get("cuts", 0)),
                        "• Proxies    : %s" % proxy_summary(px),
                    ]))
                    log("UP worker %s downtime=%ds" % (wid, dt))

            pnotes = []
            for pid, pr in px.items():
                pst = st["proxies"].get(pid, {"ok": pr["ok"]})
                prox_fails[pid] = 0 if pr["ok"] else prox_fails.get(pid, 0) + 1
                st["proxies"][pid] = {"ok": pr["ok"]}
                if pst.get("ok") and prox_fails[pid] >= 2:
                    st["proxies"][pid] = {"ok": False}
                    tg(panel_card("🔴 - #proxy_guard", [
                        "• Status  : PROXY DOWN",
                        "• Proxy   : %s (%s)" % (pr["label"], pr["via"]),
                        "• Exit IP : %s" % pr.get("exit_ip"),
                        "• Fails   : %d checks failed" % prox_fails[pid],
                        "• All now : %s" % proxy_summary(px),
                    ]))
                elif (not pst.get("ok")) and pr["ok"]:
                    st["proxies"][pid] = {"ok": True}
                    tg(panel_card("🟢 - #proxy_guard", [
                        "• Status  : PROXY UP",
                        "• Proxy   : %s (%s)" % (pr["label"], pr["via"]),
                        "• Ping    : %dms" % pr["ms"],
                        "• Exit IP : %s" % pr.get("exit_ip"),
                        "• All now : %s" % proxy_summary(px),
                    ]))
                pnotes.append("%s:%s" % (pr["label"], "UP" if pr["ok"] else "DOWN"))

            if now - st.get("last_hb", 0) >= HEARTBEAT:
                st["last_hb"] = now
                tg(panel_card("📊 - #tunnel_status", status_rows(st, wk, px, pact, psub)))
            save_state(st)
            log("tick up=" + ",".join(k + ":" + str(v["tunnel_ok"]) for k, v in wk.items()) +
                " proxies=" + str(len(px)) + " pnotes=" + ",".join(pnotes))
        except Exception as e:
            log("loop err: %s" % e)
        time.sleep(PERIOD)


if __name__ == "__main__":
    main()
