#!/usr/bin/env python3
"""Dashboard for the show watcher: live show status, alerts, log, and what to track.
Usage: python3 dashboard.py [watcher.db]   ->  http://localhost:8050   (PORT=... to change)"""
import base64
import hmac
import json
import os
import re
import socket
import sqlite3
import sys
import threading
import time
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

DB = sys.argv[1] if len(sys.argv) > 1 else "watcher.db"
PORT = int(os.environ.get("PORT", 8050))
CONFIG = "config.json"  # what to track; the watcher re-reads it every round
STOP_AT = "vm_stop_at"  # written by gcp.sh: when the cloud VM switches itself off
# if this file exists the dashboard asks for its contents as the password (any username). gcp.sh web creates it.
PASSWORD = open("dashboard_password").read().strip() if os.path.exists("dashboard_password") else None
BMS = re.compile(r"https://in\.bookmyshow\.com/cinemas/[\w-]+/[\w-]+/buytickets/[A-Za-z0-9]+/")
VERSION = str(os.path.getmtime(__file__))  # the page reloads itself when this changes


def autoreload():
    """Debug mode: restart this process when dashboard.py is saved (re-exec, same args)."""
    while True:
        time.sleep(1)
        if str(os.path.getmtime(__file__)) != VERSION:
            print("dashboard.py changed, reloading...", flush=True)
            os.execv(sys.executable, [sys.executable] + sys.argv)


def q(sql, args=()):
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(sql, args)]
    finally:
        con.close()


def write(sql, args=()):
    con = sqlite3.connect(DB, timeout=10)
    try:
        with con:
            return con.execute(sql, args).lastrowid
    finally:
        con.close()


def service():
    """running / stopped / crashed, from the heartbeat row plus a live check of its process id."""
    try:
        hb = q("SELECT * FROM heartbeat WHERE id = 1")
    except sqlite3.OperationalError:
        hb = []
    hb = hb[0] if hb else {"status": None}
    if hb["status"]:
        try:
            os.kill(hb["pid"], 0)
            alive = True
        except PermissionError:
            alive = True
        except OSError:
            alive = False
        hb["state"] = ("running" if alive else "crashed") if hb["status"] == "running" else "stopped"
    else:
        hb["state"] = "never started"
    hb["host"] = socket.gethostname()
    hb["stop_at"] = open(STOP_AT).read().strip() if os.path.exists(STOP_AT) else None
    return hb


def history(per_show=40):
    """Last few check results per show, oldest first, for the strip on each ticket."""
    out = {}
    for r in q("SELECT url, status FROM seats ORDER BY rowid DESC LIMIT 2500"):
        h = out.setdefault(r["url"], [])
        if len(h) < per_show:
            h.append(r["status"])
    return {u: h[::-1] for u, h in out.items()}


def tracking():
    c = json.load(open(CONFIG))
    return {"cinemas": c.get("cinemas", []), "movies": c.get("movies", []),
            "together": c.get("seat_defaults", {}).get("together", 2), "settings": settings(c)}


def settings(c):
    """The config.json settings the dashboard can change, in the units it shows."""
    s, (lo, hi) = c.get("seat_defaults", {}), c.get("interval_seconds", [10, 20])
    return {"together": s.get("together", 2), "back": round(s.get("back_fraction", 0.6) * 100),
            "middle": round(s.get("middle_fraction", 0.5) * 100), "wait_min": lo, "wait_max": hi,
            "parallel": c.get("parallel_seat_checks", 4), "keep_days": c.get("keep_days", 7),
            "ntfy_topic": c.get("notify", {}).get("ntfy_topic", ""),
            "auto": c.get("booking", {}).get("auto") is True,
            **{k: c.get("booking", {}).get(k, "") for k in ("gv_code", "email", "phone")}}


def _int(v, lo, hi, what):
    if type(v) is not int or not lo <= v <= hi:
        raise ValueError(f"{what} must be a whole number from {lo} to {hi}")
    return v


def apply_settings(cfg, s):
    """Validate the Settings panel's values and write them into cfg (the watcher picks them up next round)."""
    seats = {"together": _int(s["together"], 1, 10, "seats together"),
             "back_fraction": _int(s["back"], 10, 100, "back rows %") / 100,
             "middle_fraction": _int(s["middle"], 10, 100, "middle of the row %") / 100}
    lo, hi = _int(s["wait_min"], 1, 600, "shortest pause"), _int(s["wait_max"], 1, 600, "longest pause")
    if lo > hi:
        raise ValueError("the shortest pause is longer than the longest")
    topic = str(s["ntfy_topic"]).strip()
    if topic and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", topic):
        raise ValueError("an ntfy topic is letters, numbers, - and _ only")
    code, email, phone = (str(s[k]).strip() for k in ("gv_code", "email", "phone"))
    if code and not re.fullmatch(r"[A-Za-z0-9]{6,20}", code):
        raise ValueError("a gift voucher code is letters and numbers only")
    if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise ValueError("that email address doesn't look right")
    if phone and not re.fullmatch(r"\d{10}", phone):
        raise ValueError("the mobile number must be 10 digits, without +91")
    if code and not (email and phone):
        raise ValueError("a voucher code needs your email and mobile number as well")
    cfg["booking"] = {"gv_code": code, "email": email, "phone": phone, "auto": s.get("auto") is True}
    cfg.setdefault("seat_defaults", {}).update(seats)
    cfg["interval_seconds"] = [lo, hi]
    cfg["parallel_seat_checks"] = _int(s["parallel"], 1, 8, "seat maps at once")
    cfg["keep_days"] = _int(s["keep_days"], 1, 90, "days to keep")
    cfg.setdefault("notify", {})["ntfy_topic"] = topic


def cinema_url(u):
    """Any link to a BMS cinema page (with or without a date) -> the page's base link, or ValueError."""
    url = re.sub(r"/\d{8}/?$", "/", str(u).split("?")[0].strip())
    url += "" if url.endswith("/") else "/"
    if not BMS.fullmatch(url):
        raise ValueError(f"that's not a BookMyShow cinema page link: {u}")
    return url


def _strs(v):
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        raise ValueError("expected a list of text")
    return [x.strip() for x in v if x.strip()]


def _dates(v):
    d = _strs(v)
    if any(not re.fullmatch(r"\d{8}", x) for x in d):
        raise ValueError("dates must be YYYYMMDD")
    return d


def _times(v):
    """A cinema's show-time window: {"from": "HH:MM", "to": "HH:MM"} or nothing (any time)."""
    if not v:
        return None
    if not (isinstance(v, dict) and all(isinstance(v.get(k), str) and re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", v[k]) for k in ("from", "to"))):
        raise ValueError("show times need a from and a to, like 00:00 and 02:00")
    return {"from": v["from"], "to": v["to"]}


def save_tracking(body):
    """Validate the cinemas/movies sent by the page and write them into config.json (other settings untouched)."""
    cinemas = []
    for c in body["cinemas"]:
        if not c["name"].strip():
            raise ValueError("a cinema needs a name")
        cinemas.append({"name": c["name"].strip(), "url": cinema_url(c["url"]), "screens": _strs(c.get("screens", [])),
                        "enabled": c.get("enabled") is not False, **({"all_screens": True} if c.get("all_screens") is True else {}),
                        **({"times": t} if (t := _times(c.get("times"))) else {})})
    movies = []
    for m in body["movies"]:
        if not m["name"].strip():
            raise ValueError("a movie needs a name")
        movie = {"name": m["name"].strip(), "keywords": _strs(m["keywords"]) or [m["name"].strip()],
                 "dates": _dates(m["dates"]), "enabled": m.get("enabled") is not False}
        if m.get("cinemas") is not None:  # watched only at these cinemas (no key = every cinema)
            names = {c["name"] for c in cinemas}
            movie["cinemas"] = [n for n in _strs(m["cinemas"]) if n in names]
        skip = {n: [d for d in _dates(v) if d in movie["dates"]] for n, v in m.get("skip", {}).items()
                if n in {c["name"] for c in cinemas}}  # dates switched off at one cinema
        if any(skip.values()):
            movie["skip"] = {n: v for n, v in skip.items() if v}
        movies.append(movie)
    for kind, items in (("cinemas", cinemas), ("movies", movies)):
        if len({x["name"] for x in items}) < len(items):
            raise ValueError(f"two {kind} have the same name")
    if len({c["url"] for c in cinemas}) < len(cinemas):
        raise ValueError("that cinema is already tracked")
    cfg = json.load(open(CONFIG))
    cfg["cinemas"], cfg["movies"] = cinemas, movies
    if "settings" in body:
        apply_settings(cfg, body["settings"])
    with open(CONFIG + ".tmp", "w") as f:
        json.dump(cfg, f, indent=2)
    os.replace(CONFIG + ".tmp", CONFIG)  # atomic: the watcher never reads a half-written file


def send_test_alert():
    """Push a test message to the saved ntfy topic, the same way the watcher does."""
    topic = json.load(open(CONFIG)).get("notify", {}).get("ntfy_topic", "")
    if not topic:
        raise ValueError("save an ntfy topic first")
    req = urllib.request.Request(f"https://ntfy.sh/{topic}", b"If you can read this, alerts work.",
                                 {"Title": "Test alert from Seat Finder", "Priority": "urgent", "Tags": "rotating_light"})
    try:
        urllib.request.urlopen(req, timeout=15).close()
    except OSError as e:
        raise ValueError(f"ntfy didn't take it: {e}")


def start_lookup(body):
    """Queue a lookup for the watcher's browser (it can get past Cloudflare; this process can't)."""
    if body.get("kind") == "cinema":
        movies = json.load(open(CONFIG)).get("movies", [])
        job = {"url": cinema_url(body["url"]),
               "dates": sorted({d for m in movies if m.get("enabled") is not False for d in m["dates"]})}
    elif body.get("kind") == "movie":
        job = {"query": str(body["query"]).strip()[:80], "dates": _dates(body["dates"])[:5]}
        if not job["query"] or not job["dates"]:
            raise ValueError("type a movie name and pick a date")
    else:
        raise ValueError("unknown lookup")
    write("CREATE TABLE IF NOT EXISTS jobs (id INTEGER PRIMARY KEY, ts TEXT, kind TEXT, input TEXT, status TEXT, result TEXT)")
    return write("INSERT INTO jobs (ts, kind, input, status) VALUES (?, ?, ?, 'pending')",
                 (datetime.now().isoformat(" ", "seconds"), body["kind"], json.dumps(job)))


def delete_alerts(body):
    """{"delete": [ids]} removes those alerts, {"delete": "all"} clears them. Only alert rows, never other log lines."""
    ids = body.get("delete")
    if ids == "all":
        write("DELETE FROM logs WHERE msg LIKE 'ALERT:%'")
    elif isinstance(ids, list) and all(isinstance(i, int) for i in ids):
        for i in ids:
            write("DELETE FROM logs WHERE rowid = ? AND msg LIKE 'ALERT:%'", (i,))
    else:
        raise ValueError("nothing to delete")


def lookup_status(jid):
    r = q("SELECT status, result FROM jobs WHERE id = ?", (jid,))
    if not r:
        return {"status": "missing"}
    return {"status": r[0]["status"], "result": json.loads(r[0]["result"] or "null")}


def api():
    return {
        "version": VERSION,
        "service": service(),
        "tracking": tracking(),
        # per show: latest check, plus when status/free last changed. Failed checks (error/no seat map) aren't a change.
        "shows": q("""WITH latest AS (
                        SELECT s.*, s.rowid AS rid,
                               (SELECT MAX(free) FROM seats x WHERE x.url = s.url) AS max_free,
                               (SELECT COUNT(*) FROM seats x WHERE x.url = s.url) AS checks,
                               (SELECT MAX(rowid) FROM seats y WHERE y.url = s.url AND y.status NOT IN ('error', 'no seat map', 'unreadable')
                                  AND (y.status IS NOT s.status OR y.free IS NOT s.free)) AS prev_rid
                        FROM seats s JOIN (SELECT url, MAX(rowid) r FROM seats GROUP BY url) m ON s.rowid = m.r)
                      SELECT l.*, p.status AS prev_status, p.free AS prev_free, p.good AS prev_good,
                             (SELECT MIN(ts) FROM seats z WHERE z.url = l.url AND z.rowid > COALESCE(l.prev_rid, 0)
                                AND (z.status NOT IN ('error', 'no seat map', 'unreadable') OR l.status IN ('error', 'no seat map', 'unreadable'))) AS changed
                      FROM latest l LEFT JOIN seats p ON p.rowid = l.prev_rid"""),
        "history": history(),
        "alerts": q("SELECT rowid AS id, ts, msg FROM logs WHERE msg LIKE 'ALERT:%' ORDER BY rowid DESC LIMIT 50"),
        "logs": q("SELECT ts, msg FROM logs ORDER BY rowid DESC LIMIT 300"),
        "last": (q("SELECT MAX(ts) t FROM logs") or [{}])[0].get("t"),
    }


PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Show watcher</title>
<script>/* before first paint: your saved theme, else the device's */
document.documentElement.dataset.theme = localStorage.getItem("theme") || (matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");</script><style>
:root{color-scheme:light;
--bg:#fafafa;--card:#fff;--raised:#f4f4f5;--line:rgba(23,23,23,.08);--line2:rgba(23,23,23,.16);
--fg:#171717;--fg2:#525252;--mute:#737373;--accent:#b45309;--on-accent:#fff;--good:#15803d;--bad:#dc2626;
--ease:cubic-bezier(.22,1,.36,1);--sans:Inter,Geist,system-ui,-apple-system,"Segoe UI",sans-serif;
--mono:ui-monospace,"JetBrains Mono","SF Mono",Menlo,Consolas,monospace}
:root[data-theme=dark]{color-scheme:dark;--bg:#141415;--card:#19191b;--raised:#232325;--line:rgba(237,237,237,.08);
--line2:rgba(237,237,237,.16);--fg:#ededed;--fg2:#a1a1a6;--mute:#85858b;--accent:#f5a524;--on-accent:#1c1404;--good:#4cc38a;--bad:#e5484d}
*{box-sizing:border-box}[hidden]{display:none!important}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/20px var(--sans);-webkit-font-smoothing:antialiased}
.shell{max-width:1440px;margin:0 auto;padding:16px 32px 64px}
a{color:inherit}
.ico{display:inline-flex;width:16px;height:16px;flex:none}

/* header */
.top{display:flex;align-items:center;gap:12px 20px;flex-wrap:wrap;min-height:56px;margin-bottom:24px}
.brand{font-size:17px;font-weight:600}
.svc{display:inline-flex;align-items:center;gap:8px;font-weight:500}
.dot{width:8px;height:8px;border-radius:50%;background:var(--mute);flex:none}
.svc.running .dot{background:var(--good)}.svc.stuck .dot{background:var(--accent)}.svc.down .dot{background:var(--bad)}
.svc.down{color:var(--bad)}
.meta{color:var(--mute);font:12px/16px var(--mono)}
.top .end{margin-left:auto;display:flex;align-items:center;gap:12px}

/* controls */
button{font:inherit;font-weight:500;height:32px;padding:0 12px;border-radius:8px;border:1px solid var(--line2);background:var(--card);
  color:var(--fg);cursor:pointer;display:inline-flex;align-items:center;gap:8px;white-space:nowrap;
  transition:background-color .15s var(--ease),border-color .15s var(--ease),transform .15s var(--ease)}
button:hover{background:var(--raised)}button:active{transform:scale(.98)}button:disabled,input:disabled{opacity:.55;cursor:not-allowed}
button.primary{background:var(--accent);border-color:transparent;color:var(--on-accent)}
button.primary:hover{background:color-mix(in srgb,var(--accent) 86%,var(--fg))}
button.icon{width:28px;height:28px;padding:0;justify-content:center;border-color:transparent;background:transparent;color:var(--mute)}
button.icon:hover{background:var(--raised);color:var(--fg)}
input[type=text],input[type=password],input[type=time],input[type=url],input[type=date],input[type=search],input[type=number]{font:inherit;height:32px;padding:0 10px;border-radius:8px;
  border:1px solid var(--line2);background:var(--bg);color:var(--fg);width:100%;min-width:0}
input::placeholder{color:var(--mute)}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.switch{appearance:none;width:28px;height:16px;border-radius:8px;background:var(--line2);position:relative;cursor:pointer;margin:0;flex:none;
  transition:background-color .15s var(--ease)}
.switch::after{content:"";position:absolute;top:2px;left:2px;width:12px;height:12px;border-radius:50%;background:#fff;
  box-shadow:0 1px 2px rgba(0,0,0,.25);transition:transform .15s var(--ease)}
.switch:checked{background:var(--good)}.switch:checked::after{transform:translateX(12px)}

/* layout */
@media (max-width:1040px){.shell{padding:12px 16px 48px}}
details.sec+details.sec{margin-top:32px}
details.sec>summary{list-style:none;cursor:pointer;display:flex;align-items:baseline;gap:8px 12px;flex-wrap:wrap;margin-bottom:12px;border-radius:6px}
details.sec>summary::-webkit-details-marker{display:none}
details.sec:not([open])>summary{margin-bottom:0}
summary .chev{display:inline-flex;color:var(--mute);transition:transform .15s var(--ease)}
details.sec:not([open]) .chev{transform:rotate(-90deg)}
summary:hover h2{color:var(--fg2)}
h2{font-size:15px;line-height:20px;font-weight:600;margin:0;display:inline-flex;align-items:center;gap:6px}
.aside{font-weight:400;color:var(--mute);font-size:13px}
.panel{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px}

/* numbers */
.stats{display:grid;grid-template-columns:1.6fr 1fr 1fr 1fr;background:var(--card);border:1px solid var(--line);border-radius:12px;margin-bottom:40px}
.stat{padding:16px 20px}.stat+.stat{border-left:1px solid var(--line)}
.stat .n{font-size:28px;line-height:32px;font-weight:500;font-variant-numeric:tabular-nums}
.stat .l{color:var(--fg2);font-size:13px;margin-top:4px}
.stat.lead.on .n{color:var(--good)}
@media (max-width:640px){.stats{grid-template-columns:1fr 1fr}.stat:nth-child(3){border-left:0}.stat:nth-child(n+3){border-top:1px solid var(--line)}}

/* show tickets */
.legend{display:inline-flex;gap:12px;align-items:center;flex-wrap:wrap}
.legend i{display:inline-block;width:4px;height:12px;border-radius:1px;margin-right:4px;vertical-align:-1px}
.group+.group{margin-top:24px}
.group h3{font-size:14px;font-weight:500;margin:0 0 8px}.group h3 span{color:var(--mute);font-weight:400;margin-left:8px}
.tickets{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,300px),1fr));gap:12px}
.ticket{display:grid;grid-template-columns:minmax(0,1fr) 120px;background:var(--card);border:1px solid var(--line);border-radius:12px;
  text-decoration:none;transition:border-color .15s var(--ease),background-color .15s var(--ease)}
.ticket:hover{border-color:var(--line2);background:var(--raised)}
.ticket.good{border-color:color-mix(in srgb,var(--good) 55%,transparent)}
.tk-main{padding:16px 16px 12px;min-width:0}
.tk-time{font-size:22px;line-height:24px;font-weight:500;font-variant-numeric:tabular-nums}
.tk-time small{font-size:12px;color:var(--fg2);font-weight:400;margin-left:4px}
.tk-place{margin-top:8px;font-weight:500}
.tk-screen{color:var(--fg2);font-size:13px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.strip{display:flex;gap:1px;height:12px;margin-top:12px}
.strip i,.legend i{background:var(--line2)}
.strip i{flex:1 1 0;max-width:4px;border-radius:1px}
i.t-good{background:var(--good)}i.t-open{background:var(--fg2)}i.t-sold{background:color-mix(in srgb,var(--bad) 50%,transparent)}
.tk-stub{position:relative;border-left:1px dashed var(--line2);padding:16px 12px 12px 16px;display:flex;flex-direction:column;gap:2px}
.tk-stub::before,.tk-stub::after{content:"";position:absolute;left:-7px;width:12px;height:12px;border-radius:50%;background:var(--bg);border:1px solid var(--line)}
.tk-stub::before{top:-7px}.tk-stub::after{bottom:-7px}
.tk-status{font-weight:600}.good .tk-status{color:var(--good)}.sold .tk-status{color:var(--bad)}.other .tk-status{color:var(--mute)}
.tk-detail{font-size:12px;line-height:16px;color:var(--fg2)}
.tk-since{margin-top:auto;padding-top:8px;font:12px/16px var(--mono);color:var(--mute)}
.fresh .tk-since div:first-child::before{content:"";display:inline-block;width:6px;height:6px;border-radius:50%;background:var(--accent);margin-right:6px;vertical-align:1px}
.empty{color:var(--fg2);padding:24px;border:1px dashed var(--line2);border-radius:12px}

/* tracking */
.track{display:grid;grid-template-columns:1fr 1fr;gap:16px 32px}
.track .block+.block{border-left:1px solid var(--line);padding-left:32px;margin-left:-16px}
@media (max-width:900px){.track{grid-template-columns:1fr}.track .block+.block{border-left:0;padding-left:0;margin-left:0;border-top:1px solid var(--line);padding-top:16px}}
.block h3{font-size:13px;font-weight:500;color:var(--fg2);margin:0 0 4px}
.trow{display:grid;grid-template-columns:28px minmax(0,1fr) auto;align-items:center;gap:8px 12px;padding:8px 0}
.trow+.trow{border-top:1px solid var(--line)}
.trow .name{font-weight:500;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.trow .name small{font-weight:400;color:var(--mute);margin-left:8px}
.trow.off .name{color:var(--mute)}
.trow .extra{grid-column:2/4;overflow-x:auto;display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.trow .acts{display:flex;gap:2px}
.chip{display:inline-flex;align-items:center;gap:2px;height:24px;padding:0 2px 0 8px;border-radius:6px;background:var(--raised);font-size:12px;font-variant-numeric:tabular-nums}
.chip button.icon{width:20px;height:20px}
.grid{width:100%;border-collapse:collapse;font-size:12px}
.grid th{font-weight:400;text-align:left;padding:2px 4px 2px 0}
.grid td{padding:2px 4px 2px 0}
button.cin{height:24px;width:100%;justify-content:center;padding:0 8px;border-radius:6px;font-size:12px;font-weight:400;color:var(--mute);background:transparent;border:1px dashed var(--line2)}
button.cin[aria-pressed=true]{color:var(--fg);background:var(--raised);border:1px solid var(--line2)}
input.datepick{width:136px;height:24px;font-size:12px;padding:0 6px;border-radius:6px}
.adder{margin-top:12px}
.lookup{margin-top:12px;padding:12px;border-radius:10px;background:var(--raised);display:flex;flex-direction:column;gap:12px}
.lookup .row{display:flex;gap:8px}
.lookup label.f{display:flex;flex-direction:column;gap:4px;font-size:12px;color:var(--fg2)}
.found h4{margin:0;font-size:14px;font-weight:600}.found p{margin:2px 0 0;color:var(--fg2);font-size:12px;line-height:16px}
.opts{display:flex;flex-direction:column}
.opt{display:grid;grid-template-columns:16px minmax(0,1fr);gap:0 10px;padding:6px 0;cursor:pointer}
.opt input{margin:2px 0 0;accent-color:var(--accent)}
.opt small{grid-column:2;color:var(--mute);font-size:12px;line-height:16px}
.lookup details summary{cursor:pointer;color:var(--fg2);font-size:12px}
.hint{color:var(--mute);font-size:12px;line-height:16px;margin:0;font-weight:400}
.settings{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:16px 32px}
.field{display:grid;grid-template-columns:1fr auto;align-items:center;gap:2px 12px;padding:8px 0}
.field+.field{border-top:1px solid var(--line)}
.field label{color:var(--fg)}
.field .num{display:flex;align-items:center;gap:6px;color:var(--mute);font-size:12px}
.field .unit{width:28px}
.field input[type=number]{width:72px;text-align:right;font-variant-numeric:tabular-nums}
.field input[type=text],.field input[type=password]{width:180px}
.field>button{justify-self:start}
.times{display:flex;align-items:center;gap:6px;color:var(--mute);font-size:12px;margin-top:6px}.times input[type=time]{width:104px}
.field .hint{grid-column:1/-1}
.err{color:var(--bad);font-size:13px;margin:0}
.working{display:flex;gap:8px;align-items:center;color:var(--fg2);font-size:13px}
.spin{width:14px;height:14px;border:1.5px solid var(--line2);border-top-color:var(--fg2);border-radius:50%;animation:spin .8s linear infinite;flex:none}
@keyframes spin{to{transform:rotate(360deg)}}

/* alerts + log */
.alerts{list-style:none;margin:0;padding:0 16px;max-height:420px;overflow:auto}
.alerts li{display:grid;grid-template-columns:8px minmax(0,1fr) auto;gap:2px 12px;padding:12px 0;align-items:start}
.alerts-head{display:flex;justify-content:flex-end;padding:8px 8px 0}
.alerts li button.icon{margin:-4px 0}
.alerts li+li{border-top:1px solid var(--line)}
.alerts .k{width:8px;height:8px;border-radius:50%;margin-top:6px;background:var(--mute)}
.k.good{background:var(--good)}.k.new{background:var(--accent)}.k.bad{background:var(--bad)}
.alerts .b{grid-column:2;color:var(--fg2);font-size:13px}.alerts time{grid-column:2;font:12px/16px var(--mono);color:var(--mute)}
.log{max-height:360px;overflow:auto;padding:12px 16px}
.log pre{margin:0;font:12px/20px var(--mono);color:var(--fg2);white-space:pre-wrap;word-break:break-word}
#filter{width:220px;height:28px;font-size:13px;margin-bottom:8px}
</style></head><body><div class="shell">
<header class="top">
  <div class="brand">Show watcher</div>
  <div id="svc" class="svc"><span class="dot"></span><span id="svc-text">Loading</span></div>
  <div id="meta" class="meta"></div>
  <div class="end"><span id="updated" class="meta"></span><button id="theme" class="icon" type="button"></button><button id="refresh" type="button"><span data-icon="refresh"></span>Refresh</button></div>
</header>
<div class="stats">
  <div class="stat lead" id="st-good"><div class="n">–</div><div class="l">Shows with good seats now</div></div>
  <div class="stat"><div class="n" id="st-shows">–</div><div class="l">Shows watched</div></div>
  <div class="stat"><div class="n" id="st-sold">–</div><div class="l">Sold out</div></div>
  <div class="stat"><div class="n" id="st-alerts">–</div><div class="l">Alerts sent</div></div>
</div>
<details class="sec" id="sec-tracking" open><summary><h2><span class="chev"><span data-icon="chev"></span></span>Tracking</h2>
    <span class="aside" id="sum-tracking"></span></summary>
  <div class="panel track">
    <div class="block"><h3>Movies</h3><div id="movies"></div><div class="adder" id="add-movie"></div></div>
    <div class="block"><h3>Cinemas</h3><div id="cinemas"></div><div class="adder" id="add-cinema"></div></div>
  </div></details>
<details class="sec" id="sec-settings"><summary><h2><span class="chev"><span data-icon="chev"></span></span>Settings</h2>
    <span class="aside" id="sum-settings"></span></summary>
  <div class="panel settings" id="settings"></div></details>
<details class="sec" id="sec-shows" open><summary><h2><span class="chev"><span data-icon="chev"></span></span>Shows</h2>
    <span class="aside" id="sum-shows"></span>
    <span class="aside legend">Last 40 checks <span><i class="t-good"></i>good seats</span><span><i class="t-open"></i>seats free</span><span><i class="t-sold"></i>sold out</span></span></summary>
  <div id="shows"></div></details>
<details class="sec" id="sec-alerts" open><summary><h2><span class="chev"><span data-icon="chev"></span></span>Alerts</h2>
    <span class="aside" id="sum-alerts"></span></summary>
  <div class="panel" style="padding:0"><div class="alerts-head"><button type="button" id="clear-alerts"><span data-icon="trash"></span>Clear all</button></div>
    <ul class="alerts" id="alerts"></ul></div></details>
<details class="sec" id="sec-log"><summary><h2><span class="chev"><span data-icon="chev"></span></span>Log</h2>
    <span class="aside">every check, newest first</span></summary>
  <div class="panel log"><input id="filter" type="search" placeholder="Filter"><pre id="logtext"></pre></div></details>
</div><script>
const $ = s => document.querySelector(s);
const ICONS = {
  eye: '<path d="M2.06 12.35a1 1 0 0 1 0-.7 10.75 10.75 0 0 1 19.88 0 1 1 0 0 1 0 .7 10.75 10.75 0 0 1-19.88 0"/><circle cx="12" cy="12" r="3"/>',
  eyeoff: '<path d="M10.73 5.08a10.74 10.74 0 0 1 11.2 6.57 1 1 0 0 1 0 .7 10.8 10.8 0 0 1-1.44 2.49"/><path d="M14.08 14.16a3 3 0 0 1-4.24-4.24"/><path d="M17.48 17.5a10.75 10.75 0 0 1-15.42-5.15 1 1 0 0 1 0-.7 10.75 10.75 0 0 1 4.45-5.14"/><path d="m2 2 20 20"/>',
  refresh: '<path d="M3 12a9 9 0 0 1 9-9 9.75 9.75 0 0 1 6.74 2.74L21 8"/><path d="M21 3v5h-5"/><path d="M21 12a9 9 0 0 1-9 9 9.75 9.75 0 0 1-6.74-2.74L3 16"/><path d="M8 16H3v5"/>',
  plus: '<path d="M5 12h14"/><path d="M12 5v14"/>', x: '<path d="M18 6 6 18"/><path d="m6 6 12 12"/>',
  trash: '<path d="M3 6h18"/><path d="M19 6v14c0 1-1 2-2 2H7c-1 0-2-1-2-2V6"/><path d="M8 6V4c0-1 1-2 2-2h4c1 0 2 1 2 2v2"/>',
  link: '<path d="M15 3h6v6"/><path d="M10 14 21 3"/><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/>',
  search: '<circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/>', chev: '<path d="m6 9 6 6 6-6"/>',
  sun: '<circle cx="12" cy="12" r="4"/><path d="M12 2v2"/><path d="M12 20v2"/><path d="m4.93 4.93 1.41 1.41"/><path d="m17.66 17.66 1.41 1.41"/><path d="M2 12h2"/><path d="M20 12h2"/><path d="m6.34 17.66-1.41 1.41"/><path d="m19.07 4.93-1.41 1.41"/>',
  moon: '<path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z"/>'};
const svg = n => `<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${ICONS[n]}</svg>`;
const icon = n => h("span", {class: "ico", html: svg(n)});
document.querySelectorAll("[data-icon]").forEach(e => { e.className = "ico"; e.innerHTML = svg(e.dataset.icon); });

function h(tag, props, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v == null || v === false) continue;
    if (k.startsWith("on") || k === "checked" || k === "value" || k === "disabled") el[k] = v;
    else if (k === "class") el.className = v; else if (k === "html") el.innerHTML = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const c of kids.flat()) if (c != null && c !== false) el.append(c.nodeType ? c : String(c));
  return el;
}
const sleep = ms => new Promise(r => setTimeout(r, ms));
const post = (url, body) => fetch(url, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)});
const ymdDate = s => new Date(+s.slice(0, 4), +s.slice(4, 6) - 1, +s.slice(6, 8));
const prettyYmd = s => ymdDate(s).toLocaleDateString("en-GB", {weekday: "short", day: "numeric", month: "short"});
const toYmd = iso => iso.replaceAll("-", ""), toIso = s => `${s.slice(0, 4)}-${s.slice(4, 6)}-${s.slice(6, 8)}`;
const tsDate = ts => new Date(ts.replace(" ", "T"));
function ago(ts) {
  const s = (Date.now() - tsDate(ts)) / 1000;
  return s < 60 ? `${Math.max(0, Math.round(s))}s ago` : s < 3600 ? `${Math.round(s / 60)}m ago` : s < 86400 ? `${Math.round(s / 3600)}h ago` : `${Math.round(s / 86400)}d ago`;
}

let data = {logs: []}, cfg = {cinemas: [], movies: [], together: 2}, cfgJson = "";

async function refresh() {
  const btn = $("#refresh"); btn.disabled = true;
  try { const r = await fetch("api"); if (!r.ok) throw new Error(r.statusText); data = await r.json(); }
  catch (e) { $("#svc-text").textContent = "Dashboard can't read watcher.db"; $("#svc").className = "svc down"; return; }
  finally { btn.disabled = false; }
  if (window.VER && data.version !== window.VER) return location.reload();  // dashboard code changed
  window.VER = data.version;
  $("#updated").textContent = "Updated " + new Date().toLocaleTimeString("en-GB");
  renderService(data.service);
  renderTracking(data.tracking);
  const on = new Set();  // only shows of movies and cinemas that are switched on
  for (const m of cfg.movies) for (const c of cfg.cinemas) for (const d of m.dates)
    if (m.enabled !== false && c.enabled !== false && isOn(m, c, d)) on.add(`${m.name} - ${c.name} - ${d.slice(6)}/${d.slice(4, 6)}`);
  // shows the watcher stopped seeing (off BookMyShow, moved screen, or outside a cinema's time window) for 10+ min while it kept running are dropped
  const lastRound = data.service.last_round ? tsDate(data.service.last_round) : null;
  const watching = data.service.watching ? new Set(JSON.parse(data.service.watching)) : null;  // what the last round watched
  const live = data.shows.filter(s => { const [m, c, rest = ""] = s.name.split(" - ");
    if (watching && data.service.state === "running") return watching.has(s.url) && on.has(`${m} - ${c} - ${rest.slice(0, 5)}`);
    return on.has(`${m} - ${c} - ${rest.slice(0, 5)}`) && !(lastRound && (lastRound - tsDate(s.ts)) / 1000 > 600); });
  const shows = live;
  const good = live.filter(s => s.good > 0).length;
  $("#st-good .n").textContent = good; $("#st-good").classList.toggle("on", good > 0);
  $("#st-shows").textContent = live.length;
  $("#st-sold").textContent = live.filter(s => s.status === "sold out").length;
  $("#st-alerts").textContent = data.alerts.length;
  $("#sum-shows").textContent = `${live.length} shows${good ? ` · ${good} with good seats` : ""}`;
  $("#sum-alerts").textContent = data.alerts.length ? `${data.alerts.length}` : "none";
  const onM = cfg.movies.filter(m => m.enabled !== false).length, onC = cfg.cinemas.filter(c => c.enabled !== false).length;
  $("#sum-tracking").textContent = `${onM} of ${cfg.movies.length} movies · ${onC} of ${cfg.cinemas.length} cinemas · changes apply on the next round`;
  renderShows(shows);
  renderAlerts(data.alerts);
  renderLogs();
}

function renderService(sv) {
  const stuck = sv.state === "running" && sv.last_round && (Date.now() - tsDate(sv.last_round)) / 1000 > 600;
  const st = stuck ? "stuck" : sv.state;
  $("#svc").className = "svc " + (st === "running" ? "running" : st === "stuck" ? "stuck" : "down");
  $("#svc-text").textContent = {running: "Watching", stuck: "Stuck, no round in 10 min", stopped: "Stopped", crashed: "Crashed", "never started": "Not started yet"}[st];
  const bits = [`on ${sv.host}`];
  if (sv.rounds != null) bits.push(`${sv.rounds} rounds since ${sv.started.slice(11, 16)}`);
  if (sv.last_round) bits.push(`last round ${ago(sv.last_round)}`);
  if (sv.stop_at) bits.push("VM stops " + new Date(sv.stop_at).toLocaleString("en-GB", {weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit"}));
  $("#meta").textContent = bits.join(" · ");
}

// "Dune 3 - Prasads - 16/12 05:45 PM PCX Screen"
function parseName(n) {
  const p = n.split(" - ");
  if (p.length < 3) return null;
  const [dm, t, ap, ...label] = p.slice(2).join(" - ").split(" ");
  const [hh, mm] = t.split(":").map(Number);
  return {movie: p[0], cinema: p[1], dm, t: `${hh % 12 || 12}:${String(mm).padStart(2, "0")}`, ap, label: label.join(" "),
          mins: (hh % 12 + (ap === "PM" ? 12 : 0)) * 60 + mm};
}
const kind = st => st === "GOOD SEATS" ? "good" : st === "open" ? "open" : st === "sold out" ? "sold" : "other";
function statusText(s) {
  if (s.status === "GOOD SEATS") return cfg.together === 2 ? `${s.good} good ${s.good === 1 ? "pair" : "pairs"}` : `${s.good} good blocks`;
  if (s.status === "open") return `${s.free} free`;
  return {"sold out": "Sold out", "no seat map": "No seat map", error: "Check failed", unreadable: "Map unreadable"}[s.status] || s.status;
}
function detailText(s) {
  if (s.status === "GOOD SEATS") return `${s.free} free in total`;
  if (s.status === "open") return "none in the good zone";
  return "";
}
function ticket(s) {
  const k = kind(s.status);
  const fresh = s.prev_status && (Date.now() - tsDate(s.changed)) / 1000 < 900;
  const was = s.prev_status ? (s.prev_status === s.status ? `${s.prev_free ?? "–"} free` : statusText({status: s.prev_status, free: s.prev_free, good: s.prev_good}).toLowerCase()) : null;
  const hist = data.history[s.url] || [];
  return h("a", {class: `ticket ${k}${fresh ? " fresh" : ""}`, href: s.url, target: "_blank", rel: "noopener",
      title: `${s.name}\nOpens the seat map\nLast checked ${s.ts} · ${s.checks} checks · most free seen ${s.max_free ?? "–"}`},
    h("div", {class: "tk-main"},
      h("div", {class: "tk-time"}, s.t, h("small", {}, s.ap)),
      h("div", {class: "tk-place"}, s.cinema),
      h("div", {class: "tk-screen"}, s.label),
      h("div", {class: "strip", "aria-hidden": "true"}, hist.map(st => h("i", {class: "t-" + kind(st)})))),
    h("div", {class: "tk-stub"},
      h("div", {class: "tk-status"}, statusText(s)),
      h("div", {class: "tk-detail"}, detailText(s)),
      s.changed && h("div", {class: "tk-since"}, h("div", {}, "since " + s.changed.slice(11, 16)), h("div", {}, was ? "was " + was : "first seen"))));
}
function renderShows(shows) {
  const box = $("#shows"); box.textContent = "";
  if (!shows.length) return box.append(h("div", {class: "empty"}, "No shows found yet. They appear here as soon as BookMyShow lists them at your cinemas, on your screens and dates."));
  const groups = {};
  for (const s of shows) { const p = parseName(s.name); if (p) (groups[p.movie + "|" + p.dm] ||= []).push({...s, ...p}); }
  const sortKey = g => g.split("|")[1].split("/").reverse().join("") + g;  // by date (mm dd), then movie
  for (const g of Object.keys(groups).sort((a, b) => sortKey(a).localeCompare(sortKey(b)))) {
    const [movie, dm] = g.split("|"), list = groups[g];
    const ymd = (cfg.movies.find(m => m.name === movie)?.dates || []).find(d => d.slice(6) + "/" + d.slice(4, 6) === dm);
    const good = list.filter(s => s.good > 0).length;
    list.sort((a, b) => (b.good > 0) - (a.good > 0) || a.mins - b.mins || a.cinema.localeCompare(b.cinema));
    box.append(h("div", {class: "group"},
      h("h3", {}, `${movie} · ${ymd ? prettyYmd(ymd) : dm}`, h("span", {}, `${list.length} shows${good ? ` · ${good} with good seats` : ""}`)),
      h("div", {class: "tickets"}, list.map(ticket))));
  }
}
function renderAlerts(alerts) {
  const ul = $("#alerts"); ul.textContent = "";
  if (!alerts.length) return ul.append(h("li", {}, h("span"), h("span", {class: "b"}, "No alerts yet")));
  for (const a of alerts) {
    const [title, body] = a.msg.replace(/^ALERT:\s*/, "").split(" | ");
    const k = title.startsWith("Good seats") ? "good" : title.startsWith("New show") ? "new" : /blocked|failed/i.test(title) ? "bad" : "";
    ul.append(h("li", {}, h("span", {class: "k " + k}), h("span", {}, title), button("x", "Delete this alert", () => delAlerts([a.id])),
      body && h("span", {class: "b"}, body), h("time", {}, a.ts.slice(5, 16).replace("-", "/"))));
  }
}
async function delAlerts(ids) {
  const r = await post("alerts", {delete: ids});
  if (!r.ok) alert("Not deleted: " + r.statusText);
  refresh();
}
$("#clear-alerts").onclick = () => data.alerts.length && confirm(`Delete all ${data.alerts.length} alerts?`) && delAlerts("all");
// remember which sections you collapsed
document.querySelectorAll("details.sec").forEach(d => {
  const k = "open:" + d.id, v = localStorage.getItem(k);
  if (v !== null) d.open = v === "1";
  d.addEventListener("toggle", () => localStorage.setItem(k, d.open ? "1" : "0"));
});
function renderLogs() {
  const f = $("#filter").value.toLowerCase();
  $("#logtext").textContent = data.logs.filter(l => !f || l.msg.toLowerCase().includes(f)).map(l => l.ts.slice(11) + "  " + l.msg).join("\n") || "No log lines";
}

/* ---------- tracking ---------- */
const atCinema = (m, c) => !m.cinemas || m.cinemas.includes(c.name);
const isOn = (m, c, d) => atCinema(m, c) && !m.skip?.[c.name]?.includes(d);
function toggleCinema(m, c) {
  const names = cfg.cinemas.map(x => x.name);
  const now = (m.cinemas || names).filter(n => names.includes(n));
  const next = now.includes(c.name) ? now.filter(n => n !== c.name) : [...now, c.name];
  if (next.length === names.length) delete m.cinemas; else m.cinemas = next;  // all ticked = every cinema, incl. ones added later
}
function toggleCell(m, c, d) {
  const off = m.dates.filter(x => isOn(m, c, x) === (x === d));  // the dates that are off after this click
  const none = off.length === m.dates.length;
  if (none === atCinema(m, c)) toggleCinema(m, c);
  m.skip = {...m.skip, [c.name]: none ? [] : off};
  save();
}
// cinemas down the side, dates across the top: one button per movie + cinema + date
function grid(m, cinemas) {
  return h("table", {class: "grid"},
    h("tr", {}, h("td"), m.dates.map(d => h("th", {scope: "col"}, h("span", {class: "chip"}, prettyYmd(d),
      button("x", "Remove " + prettyYmd(d), () => { m.dates = m.dates.filter(x => x !== d); save(); }))))),
    cinemas.map(c => h("tr", {}, h("th", {scope: "row"}, c.name), m.dates.map(d => {
      const on = isOn(m, c, d), label = `${on ? "Watching" : "Not watching"} ${m.name} at ${c.name} on ${prettyYmd(d)}`;
      return h("td", {}, h("button", {type: "button", class: "cin", "aria-pressed": String(on), "aria-label": label, title: label,
        onclick: () => toggleCell(m, c, d)}, on ? "On" : "Off"));
    }))));
}
const split = v => v.split(",").map(x => x.trim()).filter(Boolean);
function renderTracking(t) {
  const j = JSON.stringify(t); if (j === cfgJson) return;  // unchanged: don't wipe what you're typing
  cfgJson = j; cfg = t;
  const mv = $("#movies"); mv.textContent = "";
  if (!t.movies.length) mv.append(h("p", {class: "hint"}, "No movies yet"));
  t.movies.forEach((m, i) => {
    const pick = h("input", {type: "date", class: "datepick", "aria-label": "Add a date for " + m.name, title: "Add a date",
      onchange: e => { const d = toYmd(e.target.value); if (d && !m.dates.includes(d)) { m.dates = [...m.dates, d].sort(); save(); } }});
    mv.append(trow(m, h("span", {title: "Matches: " + m.keywords.join(", ")}, m.name),
      [button("trash", "Stop tracking " + m.name, () => confirm(`Stop tracking ${m.name}?`) && (t.movies.splice(i, 1), save()))],
      [m.dates.length ? grid(m, t.cinemas) : h("p", {class: "hint"}, "Add a date to start watching"), pick]));
  });
  const cn = $("#cinemas"); cn.textContent = "";
  if (!t.cinemas.length) cn.append(h("p", {class: "hint"}, "No cinemas yet"));
  t.cinemas.forEach((c, i) => {
    const scr = h("input", {type: "text", value: (c.screens || []).join(", "), placeholder: "Every screen", "aria-label": "Screens at " + c.name,
      title: "Words to match in the screen name, comma separated", disabled: !!c.all_screens, onchange: e => { c.screens = split(e.target.value); save(); }});
    const all = h("label", {class: "times", title: "Watch every screen at " + c.name + ", whatever the box says"},
      h("input", {type: "checkbox", class: "switch", checked: !!c.all_screens, "aria-label": "All screens at " + c.name,
        onchange: e => { if (e.target.checked) c.all_screens = true; else delete c.all_screens; save(); }}), "All screens");
    const tin = k => h("input", {type: "time", value: c.times?.[k] || "", "aria-label": `Show ${k} time at ${c.name}`});
    const [t0, t1] = [tin("from"), tin("to")];
    const setTimes = () => {
      if (!t0.value !== !t1.value) return;  // wait until both are filled, or both emptied
      if (t0.value) c.times = {from: t0.value, to: t1.value}; else delete c.times;
      save();
    };
    t0.onchange = t1.onchange = setTimes;
    const times = h("span", {class: "times", title: "Only shows that start in this window. Empty = any time. Midnight premiere? Try 00:00 to 02:00. Only the screens above are watched, unless All screens is on"}, "Shows from", t0, "to", t1);
    const open = h("a", {class: "ico-link", href: c.url + (t.movies[0]?.dates[0] || ""), target: "_blank", rel: "noopener", title: "Open on BookMyShow", "aria-label": "Open " + c.name + " on BookMyShow"}, icon("link"));
    open.style.cssText = "display:inline-flex;width:28px;height:28px;align-items:center;justify-content:center;color:var(--mute);border-radius:8px";
    cn.append(trow(c, h("span", {}, c.name),
      [open, button("trash", "Stop tracking " + c.name, () => confirm(`Stop tracking ${c.name}?`) && (t.cinemas.splice(i, 1), save()))],
      [scr, all, times]));
  });
  renderSettings(t.settings);
}
const SETTINGS = [
  ["Good seats", [
    ["together", "Seats together", 1, 10, "", "Alert when this many free seats sit side by side"],
    ["back", "Back rows", 10, 100, "%", "60% = only the back 60% of rows count"],
    ["middle", "Middle of the row", 10, 100, "%", "50% = skip a quarter of each row at both ends"]]],
  ["Checking", [
    ["wait_min", "Pause, at least", 1, 600, "s", ""],
    ["wait_max", "Pause, at most", 1, 600, "s", "A random pause in this range between rounds"],
    ["parallel", "Seat maps at once", 1, 8, "", "More is faster but needs more CPU. 4 suits a 2-CPU VM"]]],
  ["History and alerts", [
    ["keep_days", "Keep checks for", 1, 90, "days", "Older checks and log lines are deleted. Alerts are kept"],
    ["ntfy_topic", "ntfy topic", 0, 0, "", "Your phone subscribes to this in the ntfy app. Empty = no phone alerts"]]],
  ["Auto-booking", [
    ["email", "Email for the ticket", 0, 0, "", ""],
    ["phone", "Mobile number", 0, 0, "", "10 digits, without +91"],
    ["gv_code", "Gift voucher code", 0, 0, "", "When good seats appear, the watcher books them and pays with this code, once. Empty = alerts only"],
    ["auto", "Book without asking", 0, 0, "", "On: books the first good seat straight away. Off: holds it and asks on your phone. If you don't tap Book it within 3 minutes, the seat is let go"]]],
];
const TEXT = ["ntfy_topic", "gv_code", "email", "phone"];
function renderSettings(s) {
  $("#sum-settings").textContent = `${s.together} together · back ${s.back}% · middle ${s.middle}% · ${s.wait_min}–${s.wait_max} s pause${s.gv_code ? (s.auto ? " · books without asking" : " · asks before booking") : ""}`;
  const box = $("#settings"); box.textContent = "";
  SETTINGS.forEach(([title, fields]) => box.append(h("div", {class: "block"}, h("h3", {}, title), ...fields.map(([k, label, lo, hi, unit, hint]) => {
    const id = "set-" + k, text = TEXT.includes(k);
    if (k === "auto") return h("div", {class: "field"}, h("label", {for: id}, label),
      h("input", {id, type: "checkbox", class: "switch", checked: s[k], onchange: e => { cfg.settings = {...s, [k]: e.target.checked}; save(); }}),
      h("p", {class: "hint"}, hint));
    const input = h("input", text ? {id, type: k === "gv_code" ? "password" : "text", value: s[k], spellcheck: "false", autocomplete: "off"}
                                  : {id, type: "number", value: s[k], min: lo, max: hi, step: 1, inputmode: "numeric"});
    let eye = null;
    if (k === "gv_code") {
      input.disabled = !s.gv_code && !(s.email && s.phone);  // a saved code can always be cleared
      if (input.disabled) hint = "Add your email and mobile number first";
      eye = button("eye", "Show code", () => {
        const show = input.type === "password", label = show ? "Hide code" : "Show code";
        input.type = show ? "text" : "password";
        eye.replaceChildren(icon(show ? "eyeoff" : "eye")); eye.title = label; eye.setAttribute("aria-label", label);
      });
      eye.disabled = input.disabled;
    }
    input.onchange = () => {
      const v = text ? input.value.trim() : Number(input.value);
      if (!text && !(Number.isInteger(v) && v >= lo && v <= hi)) { alert(`${label}: a whole number from ${lo} to ${hi}`); cfgJson = ""; return renderTracking(cfg); }
      if (k === "ntfy_topic" && v === "" && !confirm("Without a topic you won't get phone alerts. Clear it?")) { input.value = s[k]; return; }
      cfg.settings = {...s, [k]: v};
      if (k === "wait_min" && v > cfg.settings.wait_max) cfg.settings.wait_max = v;
      if (k === "wait_max" && v < cfg.settings.wait_min) cfg.settings.wait_min = v;
      save();
    };
    return h("div", {class: "field"}, h("label", {for: id}, label), h("span", {class: "num"}, input, eye || h("span", {class: "unit"}, unit)), hint && h("p", {class: "hint"}, hint),
      k === "gv_code" && !input.disabled && h("div", {class: "hint"}, h("a", {href: "https://in.bookmyshow.com/giftcards", target: "_blank", rel: "noopener",
        onclick: () => { if (input.value) navigator.clipboard?.writeText(input.value).catch(() => {}); }}, "Check balance"),
        " Copies your code and opens BookMyShow. Click Check Gift Card Balance there and paste"));
  }), title === "History and alerts" && testButton())));
}
function testButton() {
  const msg = h("span", {class: "hint", role: "status"});
  const b = h("button", {type: "button", onclick: async () => {
    msg.textContent = "Sending…";
    const r = await post("test-alert", {});
    msg.textContent = r.ok ? "Sent. Check your phone." : "Failed: " + r.statusText;
  }}, "Send test alert");
  return h("div", {class: "field"}, b, msg);
}
function button(ic, label, onclick) { return h("button", {class: "icon", type: "button", title: label, "aria-label": label, onclick}, icon(ic)); }
function trow(item, name, acts, extra) {
  return h("div", {class: "trow" + (item.enabled === false ? " off" : "")},
    h("input", {type: "checkbox", class: "switch", checked: item.enabled !== false, title: item.enabled !== false ? "Watching. Switch off to pause" : "Paused. Switch on to watch",
      "aria-label": "Watch " + item.name, onchange: e => { item.enabled = e.target.checked; save(); }}),
    h("div", {class: "name"}, name), h("div", {class: "acts"}, acts), extra && h("div", {class: "extra"}, extra));
}
async function save() {
  const r = await post("config", cfg);
  if (!r.ok) alert("Not saved: " + r.statusText);
  cfgJson = ""; await refresh();  // re-render from what's really in config.json
  return r.ok;
}

/* ---------- add: look it up first, then confirm ---------- */
async function lookup(body, box) {
  const r = await post("lookup", body);
  if (!r.ok) throw new Error(r.statusText);
  const {id} = await r.json(), t0 = Date.now();
  for (;;) {
    const secs = Math.round((Date.now() - t0) / 1000);
    box.replaceChildren(h("div", {class: "working"}, h("span", {class: "spin"}),
      secs < 3 ? "Asking the watcher" : `Opening BookMyShow in the watcher's browser · ${secs}s (usually under a minute)`));
    await sleep(1500);
    const j = await (await fetch("lookup?id=" + id)).json();
    if (j.status === "done") return j.result;
    if (j.status === "failed") throw new Error(j.result.error);
    if (j.status === "pending" && secs > 15 && data.service.state !== "running") throw new Error("The watcher isn't running, so nothing can open BookMyShow. Start it and try again");
    if (secs > 180) throw new Error("No answer after 3 minutes. Check the log");
  }
}
function adder(boxId, label, form) {
  const box = $(boxId);
  const idle = () => box.replaceChildren(h("button", {type: "button", onclick: () => form(box, idle)}, icon("plus"), label));
  idle();
}
const cancel = idle => h("button", {type: "button", onclick: idle}, "Cancel");

adder("#add-cinema", "Add cinema", (box, idle) => {
  const url = h("input", {type: "url", placeholder: "https://in.bookmyshow.com/cinemas/…", required: true});
  const out = h("div");
  const go = async e => {
    e.preventDefault();
    try { showCinema(await lookup({kind: "cinema", url: url.value}, out), out, idle); }
    catch (err) { out.replaceChildren(h("p", {class: "err"}, err.message)); }
  };
  box.replaceChildren(h("form", {class: "lookup", onsubmit: go},
    h("label", {class: "f"}, "Cinema page link", url),
    h("p", {class: "hint"}, "Open the cinema on BookMyShow, the page that lists all its showtimes, and copy the link from the address bar"),
    h("div", {class: "row"}, h("button", {class: "primary"}, icon("search"), "Look up"), cancel(idle)), out));
  url.focus();
});
function showCinema(res, out, idle) {
  out.previousElementSibling.hidden = true;  // the Look up row
  const short = res.venue.split(":")[0].trim();
  const dupe = cfg.cinemas.find(c => c.url === res.url);
  const name = h("input", {type: "text", value: short});
  const boxes = res.screens.map(s => ({s, cb: h("input", {type: "checkbox"})}));
  const when = res.screens.length ? `Screens with shows on ${prettyYmd(res.date)}` : "No shows listed yet, so there are no screens to pick from";
  out.replaceChildren(h("div", {class: "found"}, h("h4", {}, res.venue || "Cinema found"), h("p", {}, res.address)),
    h("div", {}, h("h3", {class: "hint", style: "margin:0 0 4px"}, when),
      h("div", {class: "opts"}, boxes.map(({s, cb}) => h("label", {class: "opt", title: s.movies.join("\n")},
        cb, h("span", {}, s.label), h("small", {}, `${s.screen} · ${s.shows} ${s.shows === 1 ? "show" : "shows"}`)))),
      res.screens.length > 0 && h("p", {class: "hint"}, "Tick the screens you want. Leave all unticked to watch every screen")),
    h("label", {class: "f"}, "Name on the dashboard", name),
    dupe ? h("p", {class: "err"}, `Already tracked as ${dupe.name}`) :
    h("div", {class: "row"}, h("button", {type: "button", class: "primary", onclick: async () => {
      cfg.cinemas.push({name: name.value.trim() || short, url: res.url, screens: boxes.filter(b => b.cb.checked).map(b => b.s.label), enabled: true});
      if (await save()) idle();
    }}, "Track this cinema"), cancel(idle)));
}

adder("#add-movie", "Add movie", (box, idle) => {
  const q = h("input", {type: "text", placeholder: "e.g. Dune", required: true});
  const firstDate = cfg.movies.flatMap(m => m.dates).sort()[0];
  const d = h("input", {type: "date", required: true, value: firstDate ? toIso(firstDate) : new Date().toISOString().slice(0, 10)});
  const out = h("div");
  const go = async e => {
    e.preventDefault();
    try { showMovie(await lookup({kind: "movie", query: q.value, dates: [toYmd(d.value)]}, out), out, idle); }
    catch (err) { out.replaceChildren(h("p", {class: "err"}, err.message)); }
  };
  box.replaceChildren(h("form", {class: "lookup", onsubmit: go},
    h("label", {class: "f"}, "Movie name", q), h("label", {class: "f"}, "Date", d),
    h("p", {class: "hint"}, "The watcher checks what's listed at your cinemas on that date"),
    h("div", {class: "row"}, h("button", {class: "primary"}, icon("search"), "Look up"), cancel(idle)), out));
  q.focus();
});
function showMovie(res, out, idle) {
  out.previousElementSibling.hidden = true;
  const opt = e => ({e, cb: h("input", {type: "checkbox", checked: e.match})});
  const match = res.events.filter(e => e.match).map(opt), rest = res.events.filter(e => !e.match).map(opt);
  const row = ({e, cb}) => h("label", {class: "opt"}, cb, h("span", {}, e.name),
    h("small", {}, Object.entries(e.at).map(([c, n]) => `${c} ${n}`).join(" · ") + ` · ${e.on_screens} on your screens`));
  const name = h("input", {type: "text", value: res.query});
  out.replaceChildren(...[
    h("h3", {class: "hint", style: "margin:0"}, `Listed at your cinemas on ${res.dates.map(prettyYmd).join(", ")}`),
    match.length ? h("div", {class: "opts"}, match.map(row))
      : h("p", {class: "hint"}, `Nothing called “${res.query}” is listed yet. If you track it anyway, it's picked up as soon as a movie whose title contains “${res.query}” appears`),
    rest.length > 0 && h("details", {}, h("summary", {}, `Not it? Everything else showing (${rest.length})`), h("div", {class: "opts"}, rest.map(row))),
    res.failed.length > 0 && h("p", {class: "err"}, "Couldn't read: " + res.failed.join(", ")),
    h("label", {class: "f"}, "Name on the dashboard", name),
    h("div", {class: "row"}, h("button", {type: "button", class: "primary", onclick: async () => {
      const picked = [...match, ...rest].filter(o => o.cb.checked).map(o => o.e.name);
      cfg.movies.push({name: name.value.trim() || res.query, keywords: picked.length ? picked : [res.query], dates: res.dates, enabled: true});
      if (await save()) idle();
    }}, "Track this movie"), cancel(idle))].filter(Boolean));
}

$("#filter").oninput = renderLogs;
$("#refresh").onclick = refresh;
function showTheme() {  // the button shows where it takes you
  const dark = document.documentElement.dataset.theme === "dark", b = $("#theme");
  b.innerHTML = svg(dark ? "sun" : "moon"); b.title = b.ariaLabel = dark ? "Switch to light mode" : "Switch to dark mode";
}
$("#theme").onclick = () => {
  const t = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  document.documentElement.dataset.theme = t; localStorage.setItem("theme", t); showTheme();
};
matchMedia("(prefers-color-scheme: dark)").addEventListener("change", e => {  // follow the device until you pick one
  if (!localStorage.getItem("theme")) { document.documentElement.dataset.theme = e.matches ? "dark" : "light"; showTheme(); }
});
showTheme();
refresh(); setInterval(refresh, 10000);
</script></body></html>"""


class H(BaseHTTPRequestHandler):
    def authorized(self):
        if not PASSWORD:
            return True
        try:
            given = base64.b64decode(self.headers.get("Authorization", "")[6:]).decode().split(":", 1)[1]
        except (ValueError, IndexError):
            given = ""
        if hmac.compare_digest(given.encode(), PASSWORD.encode()):
            return True
        time.sleep(1)  # slows down guessing
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="Show watcher", charset="UTF-8"')
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    def reply(self, body, ctype="application/json", code=200):
        body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if not self.authorized():
            return
        # JSON-only: a cross-site page can't send this without a CORS preflight, which we never answer
        path = urlparse(self.path).path
        if path not in ("/config", "/lookup", "/alerts", "/test-alert") or self.headers.get("Content-Type") != "application/json":
            return self.send_error(400, "bad request")
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            if path == "/config":
                save_tracking(body)
                return self.reply({"ok": True})
            if path == "/test-alert":
                send_test_alert()
                return self.reply({"ok": True})
            if path == "/alerts":
                delete_alerts(body)
                return self.reply({"ok": True})
            return self.reply({"id": start_lookup(body)})
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            return self.send_error(400, str(e))

    def do_GET(self):
        if not self.authorized():
            return
        u = urlparse(self.path)
        try:
            if u.path == "/api":
                return self.reply(api())
            if u.path == "/lookup":
                return self.reply(lookup_status(int(parse_qs(u.query).get("id", ["0"])[0])))
        except sqlite3.Error as e:
            return self.send_error(503, f"watcher.db not readable yet: {e}")
        except ValueError:
            return self.send_error(400, "bad id")
        self.reply(PAGE.encode(), "text/html; charset=utf-8")

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    threading.Thread(target=autoreload, daemon=True).start()
    print(f"Dashboard: http://localhost:{PORT}  (reloads itself when dashboard.py changes)", flush=True)
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
