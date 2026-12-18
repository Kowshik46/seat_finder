#!/usr/bin/env python3
"""
Watch BookMyShow cinema pages for target movies on chosen screens/dates, check each
matching show's seat map, and alert only when good seats (back rows, middle, together) free up.

Usage:  python watcher.py config.json
"""
import asyncio
import json
import random
import re
import secrets
import smtplib
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path

from playwright.async_api import async_playwright
import os
# VS Code (snap) terminals leak GTK/GSettings paths that crash Chrome; restore the normal desktop env.
for _k in [k for k in os.environ if k.startswith(("SNAP", "GTK_", "GDK_", "GIO_", "GSETTINGS_")) or k == "LOCPATH"]:
    del os.environ[_k]
for _k in ("XDG_DATA_DIRS", "XDG_CONFIG_DIRS"):
    if _k + "_VSCODE_SNAP_ORIG" in os.environ:
        os.environ[_k] = os.environ.pop(_k + "_VSCODE_SNAP_ORIG")

CFG_PATH = Path(sys.argv[1] if len(sys.argv) > 1 else "config.json")  # re-read every round; the dashboard edits it
CFG = json.loads(CFG_PATH.read_text())
NOTIFY = CFG.get("notify", {})
SHOTS = Path("shots")
SHOTS.mkdir(exist_ok=True)
BLOCK_MARKERS = ("just a moment", "access denied", "verify you are human", "attention required")


DB = sqlite3.connect(CFG.get("db", "watcher.db"), isolation_level=None)  # autocommit
DB.executescript("""
CREATE TABLE IF NOT EXISTS logs  (ts TEXT, msg TEXT);
CREATE TABLE IF NOT EXISTS seats (ts TEXT, name TEXT, url TEXT, status TEXT, free INT, good INT);
CREATE TABLE IF NOT EXISTS heartbeat (id INTEGER PRIMARY KEY CHECK (id = 1), pid INT, started TEXT, last_round TEXT, rounds INT, status TEXT);
-- lookups asked for by the dashboard ("is this the cinema/movie you meant?"), answered by the watcher's browser
CREATE TABLE IF NOT EXISTS jobs (id INTEGER PRIMARY KEY, ts TEXT, kind TEXT, input TEXT, status TEXT, result TEXT);
CREATE INDEX IF NOT EXISTS seats_url ON seats (url);  -- the dashboard looks up history per show
""")
try:  # added later: seat-map urls watched in the last round, so the dashboard shows only those
    DB.execute("ALTER TABLE heartbeat ADD COLUMN watching TEXT")
except sqlite3.OperationalError:
    pass  # already there


def prune(keep_days):
    """Drop seat checks and log lines older than keep_days (alerts stay). ~0.5 MB per show per day otherwise."""
    cutoff = f"datetime('now', 'localtime', '-{int(keep_days)} days')"
    n = DB.execute(f"DELETE FROM seats WHERE ts < {cutoff}").rowcount
    n += DB.execute(f"DELETE FROM logs WHERE ts < {cutoff} AND msg NOT LIKE 'ALERT:%'").rowcount
    DB.execute(f"DELETE FROM jobs WHERE ts < {cutoff}")
    if n:
        log(f"cleaned up {n} rows older than {keep_days} days")


def heartbeat(status=None, round_done=False, watching=()):
    """Single-row service status: started/running/stopped + last completed round and the seat maps it watched."""
    now = datetime.now().isoformat(" ", "seconds")
    if status == "running":
        DB.execute("INSERT OR REPLACE INTO heartbeat (id, pid, started, last_round, rounds, status) VALUES (1, ?, ?, NULL, 0, 'running')", (os.getpid(), now))
    elif round_done:
        DB.execute("UPDATE heartbeat SET last_round = ?, rounds = rounds + 1, watching = ? WHERE id = 1", (now, json.dumps(list(watching))))
    elif status:
        DB.execute("UPDATE heartbeat SET status = ? WHERE id = 1 AND pid = ?", (status, os.getpid()))


def log(msg):
    now = datetime.now()
    print(f"[{now:%H:%M:%S}] {msg}", flush=True)
    DB.execute("INSERT INTO logs VALUES (?, ?)", (now.isoformat(" ", "seconds"), str(msg)))


def record(sw, status, free=None, good=None):
    """One row per seat check, for the dashboard."""
    DB.execute("INSERT INTO seats VALUES (?, ?, ?, ?, ?, ?)",
               (datetime.now().isoformat(" ", "seconds"), sw["name"], sw["url"], status, free, good))


# ---------------- notifiers ----------------
def _http(url, data=None, headers=None):
    req = urllib.request.Request(url, data=data, headers=headers or {})
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.status


def notify(title, body, click_url=None, actions=None):
    print("\a", end="", flush=True)  # terminal bell
    log(f"ALERT: {title} | {body}")

    topic = NOTIFY.get("ntfy_topic")
    if topic:
        try:
            h = {"Title": title.encode("utf-8"), "Priority": "urgent", "Tags": "rotating_light"}
            if click_url:
                h["Click"] = click_url
                h["Actions"] = f"view, Book now, {click_url}, clear=true"
            if actions:
                h["Actions"] = actions
            _http(f"https://ntfy.sh/{topic}", body.encode("utf-8"), h)
        except Exception as e:
            log(f"ntfy failed: {e}")

    wa = NOTIFY.get("callmebot_whatsapp")
    if wa and wa.get("phone") and wa.get("apikey"):
        try:
            text = f"{title}\n{body}\n{click_url or ''}"
            q = urllib.parse.urlencode({"phone": wa["phone"], "text": text, "apikey": wa["apikey"]})
            _http(f"https://api.callmebot.com/whatsapp.php?{q}")
        except Exception as e:
            log(f"whatsapp failed: {e}")

    em = NOTIFY.get("email")
    if em and em.get("user") and em.get("app_password"):
        try:
            m = EmailMessage()
            m["Subject"], m["From"], m["To"] = title, em["user"], em.get("to", em["user"])
            m.set_content(f"{body}\n\n{click_url or ''}")
            with smtplib.SMTP_SSL(em.get("smtp", "smtp.gmail.com"), 465, timeout=20) as s:
                s.login(em["user"], em["app_password"])
                s.send_message(m)
        except Exception as e:
            log(f"email failed: {e}")


# ---------------- page check ----------------
# BMS cinema pages embed every show (EventName, EventCode, ShowTimes[SessionId, Attributes, ScreenName]) in this.
STATE_JS = "() => JSON.stringify(window.__INITIAL_STATE__ || null)"


def _walk(o):
    if isinstance(o, dict):
        yield o
        o = o.values()
    if isinstance(o, (list, type({}.values()))):
        for v in o:
            yield from _walk(v)


def in_window(show_time, times):
    """Does a show time like "12:55 AM" start inside times = {"from": "HH:MM", "to": "HH:MM"} (24 h)? No window = any time.
    A window can cross midnight: 22:00 to 02:00 covers 11 PM and 1 AM."""
    if not times:
        return True
    try:
        t = datetime.strptime(show_time.strip().upper(), "%I:%M %p")
    except ValueError:
        return True  # a time format we don't know: better an extra show than a missed one
    m = t.hour * 60 + t.minute
    (h0, m0), (h1, m1) = (map(int, times[k].split(":")) for k in ("from", "to"))
    a, b = h0 * 60 + m0, h1 * 60 + m1
    return a <= m <= b if a <= b else m >= a or m <= b


def find_shows(state, keywords, screens, date, times=None):
    """Shows on `date` whose EventName matches a keyword, whose screen label/name matches `screens` (any if empty)
    and whose start time is inside the `times` window (any if empty). Both filters apply together."""
    out = {}
    for ev in _walk(state):
        if "EventCode" not in ev or not isinstance(ev.get("ShowTimes"), list):
            continue
        if not any(k.lower() in ev.get("EventName", "").lower() for k in keywords):
            continue
        for st in ev["ShowTimes"]:
            label = f"{st.get('Attributes', '')} {st.get('ScreenName', '')}"
            if st.get("ShowDateCode", date) != date or screens and not any(x.lower() in label.lower() for x in screens) \
                    or not in_window(st.get("ShowTime", ""), times):
                continue
            out[st["SessionId"]] = {"code": ev["EventCode"], "sid": st["SessionId"], "time": st.get("ShowTime", ""),
                                    "label": st.get("Attributes") or st.get("ScreenName", ""), "date": date}
    return list(out.values())


def seat_url(cinema_url, show):
    """.../cinemas/<city>/<slug>/buytickets/<VENUE>/<date>  ->  .../movies/<city>/seat-layout/<ET>/<VENUE>/<sid>/<date>"""
    p = cinema_url.rstrip("/").split("/")
    city, venue = p[p.index("cinemas") + 1], p[-2]
    return f"https://in.bookmyshow.com/movies/{city}/seat-layout/{show['code']}/{venue}/{show['sid']}/{show['date']}"


async def load_state(page, url):
    """Load a cinema page; return its show data, "BLOCKED", or None on error."""
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=45000)
        await page.wait_for_timeout(2000)
        for _ in range(10):  # Cloudflare's "Verifying..." check usually passes by itself within a few seconds
            title = (await page.title()) or ""
            if not any(m in title.lower() for m in BLOCK_MARKERS):
                break
            await page.wait_for_timeout(2000)
        if any(m in title.lower() for m in BLOCK_MARKERS):
            log(f"{url}: BLOCKED ({title})")
            return "BLOCKED"
        raw = await page.evaluate(STATE_JS)
        return json.loads(raw) if raw else None
    except Exception as e:
        log(f"{url}: load error {type(e).__name__}: {e}")
        return None


# ---------------- seat check ----------------
# BMS draws the seat map on a <canvas>; read its pixels. Screen is at the bottom, so top rows = back.
CANVAS_JS = """() => {
  let cs = [...document.querySelectorAll('canvas')].filter(c => c.width > 300);
  if (!cs.length) return null;
  const big = Math.max(...cs.map(c => c.width));
  cs = cs.filter(c => c.width > big / 2);  // the little minimap that shows after "Select Seats" isn't the seat map
  const w = Math.max(...cs.map(c => c.width)), h = Math.max(...cs.map(c => c.height));
  const o = document.createElement('canvas'); o.width = w; o.height = h;
  const g = o.getContext('2d'); g.fillStyle = '#fff'; g.fillRect(0, 0, w, h);
  cs.forEach(c => g.drawImage(c, 0, 0));
  const d = g.getImageData(0, 0, w, h).data;
  let s = ''; for (let i = 0; i < d.length; i += 32768) s += String.fromCharCode.apply(null, d.subarray(i, i + 32768));
  return [w, h, btoa(s)];
}"""


def _cls(r, g, b):
    """0 = nothing, 1 = sold seat, 2 = available (green) or bestseller (yellow) seat."""
    if g > r + 40 and g > b + 30 or r > 200 and g > 140 and b < 120:
        return 2
    if 215 <= r <= 240 and abs(r - g) < 6 and abs(g - b) < 6:
        return 1
    return 0


def _runs(counts, min_count):
    """[start, end) spans where counts >= min_count."""
    out, start = [], None
    for i, c in enumerate(counts + [0]):
        if c >= min_count and start is None:
            start = i
        elif c < min_count and start is not None:
            out.append((start, i))
            start = None
    return out


def find_seats(rgb, w, h, ys=None):
    """rgb: bytes, 3 or 4 bytes/pixel. Returns rows (back to front) of [(x_center, available)].
    If `ys` is a list, each row's vertical centre is appended to it (used to click seats)."""
    step = len(rgb) // (w * h)
    cls = [_cls(rgb[i], rgb[i + 1], rgb[i + 2]) for i in range(0, w * h * step, step)]
    rows_y = _runs([sum(1 for v in cls[y * w:(y + 1) * w] if v) for y in range(h)], 3)
    if not rows_y:
        return []
    med_h = sorted(b - a for a, b in rows_y)[len(rows_y) // 2]
    rows = []
    for a, b in (r for r in rows_y if r[1] - r[0] >= med_h * 0.6):  # drops thin divider lines
        cols = [[cls[y * w + x] for y in range(a, b)] for x in range(w)]
        spans = _runs([sum(1 for v in c if v) for c in cols], 2)
        seats = [((x0 + x1) / 2, any(2 in cols[x] for x in range(x0, x1)), x1 - x0) for x0, x1 in spans]
        if seats:
            med_w = sorted(s[2] for s in seats)[len(seats) // 2]
            rows.append([(x, av) for x, av, sw in seats if sw >= med_w * 0.5])
            if ys is not None:
                ys.append((a + b) / 2)
    return rows


def good_blocks(rows, back_fraction=0.6, middle_fraction=0.5, together=2):
    """Blocks of `together` adjacent free seats in the back `back_fraction` rows and middle `middle_fraction` width.
    Returns [(row_from_back, together, first_seat_index)] (row 1 = last row). A longer run counts once:
    the run passes `together` on its way up, so 3 or 4 free in a row is one block, not overlapping ones."""
    xs = [x for r in rows for x, _ in r]
    if not xs:
        return []
    lo, hi = min(xs), max(xs)
    m0, m1 = lo + (hi - lo) * (1 - middle_fraction) / 2, hi - (hi - lo) * (1 - middle_fraction) / 2
    pitch = sorted(b[0] - a[0] for r in rows for a, b in zip(r, r[1:]))[0] if any(len(r) > 1 for r in rows) else 1
    out = []
    for i, r in enumerate(rows[: max(1, round(len(rows) * back_fraction))]):
        run, prev, start = 0, None, 0
        for j, (x, av) in enumerate(r):
            ok = av and m0 <= x <= m1
            run = run + 1 if ok and prev is not None and x - prev <= pitch * 1.5 else (1 if ok else 0)
            start = j if run == 1 else start
            prev = x if ok else None
            if run == together:
                out.append((i + 1, together, start))
    return out


def without(rows, blocks):
    """The same rows with these blocks' seats marked as taken, so good_blocks offers their neighbours instead."""
    gone = {(r - 1, i) for r, n, start in blocks for i in range(start, start + n)}
    return [[(x, av and (i, j) not in gone) for j, (x, av) in enumerate(row)] for i, row in enumerate(rows)]


async def check_seats(page, sw, state, first):
    url = sw["url"]
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=45000)
        try:
            await page.wait_for_load_state("networkidle", timeout=10000)
        except Exception:
            pass
        data = None
        for _ in range(15):  # wait up to ~15s for the seat canvas, or a sold-out message
            try:
                data = await page.evaluate(CANVAS_JS)
                if data:
                    await page.wait_for_timeout(1000)  # let it finish drawing
                    data = await page.evaluate(CANVAS_JS) or data
                    break
                if "sold out" in (await page.inner_text("body")).lower():
                    log(f"{sw['name']}: sold out")
                    record(sw, "sold out", 0, 0)
                    return
            except Exception as e:
                if "context was destroyed" not in str(e) and "navigat" not in str(e):
                    raise
                data = None  # page redirected mid-read (BMS does this); just look again
            await page.wait_for_timeout(1000)
    except Exception as e:
        log(f"{sw['name']}: seat load error {type(e).__name__}: {e}")
        record(sw, "error")
        return
    if not data:
        log(f"{sw['name']}: no seat map (blocked, or show not open)")
        record(sw, "no seat map")
        return
    import base64
    w, h, b64 = data
    rows = find_seats(base64.b64decode(b64), w, h)
    if sum(len(r) for r in rows) < 20:  # a canvas, but no seat grid we recognise: don't pretend it's sold out
        log(f"{sw['name']}: seat map unreadable ({len(rows)} rows found), screenshot saved")
        await page.screenshot(path=str(SHOTS / f"unreadable_{int(time.time())}.png"))
        record(sw, "unreadable")
        return
    skipped = state.setdefault("skipped", set())  # seats you passed on: they come back as free once BMS lets go of them
    blocks = good_blocks(without(rows, skipped), sw.get("back_fraction", 0.6), sw.get("middle_fraction", 0.5), sw.get("together", 2))
    free = sum(av for r in rows for _, av in r)
    log(f"{sw['name']}: {len(rows)} rows, {free} free seats, {len(blocks)} good block(s)")
    record(sw, "GOOD SEATS" if blocks else "open", free, len(blocks))
    new = set(blocks) - state.get("seen", set())  # alert on blocks we haven't seen, not just a higher count
    if new and can_book(sw.get("together", 2)):  # go straight for the seat, every second counts; book() sends its own alerts
        no = await book(page, sw, sw.get("together", 2), skipped=skipped)
        if no:
            skipped.add(no)
            blocks = []  # look at the other good seats again next round
    elif new:
        where = ", ".join(sorted({f"row {r} from back" for r, _, _ in new}))
        await page.screenshot(path=str(SHOTS / f"seats_{int(time.time())}.png"))
        notify(f"Good seats: {sw['name']}", f"{len(new)} new block(s) of {sw.get('together', 2)} together: {where}", url)
    state["seen"] = set(blocks)


# ---------------- booking (guest checkout + gift voucher) ----------------
BOOK_LOCK = asyncio.Lock()  # one booking at a time: a voucher can only be spent once
ASK_SECONDS = 180  # time to press "Book it"; BMS lets go of an unpaid seat after a few minutes


def seat_label(text):
    """The seats as the order page names them, like "GOLD - B21", or "" if they aren't there."""
    m = re.search(r"[A-Z][A-Z. ]* - [A-Z]{1,2}\d{1,3}(, ?[A-Z]{1,2}\d{1,3})*\b", text)
    return m.group() if m else ""


def read_answer(lines):
    """ntfy's JSON lines -> was the "Book it" button pressed?"""
    msgs = (json.loads(ln) for ln in lines.splitlines() if ln.strip())
    return any(m.get("event") == "message" and m.get("message") == "book" for m in msgs)


async def ask(title, body, url):
    """Push a question with a Book it button. True if it's pressed within ASK_SECONDS, otherwise False.
    The button posts to a random one-off ntfy topic, so the answer doesn't buzz your phone and nobody can guess it."""
    reply = "https://ntfy.sh/sf-" + secrets.token_hex(16)
    notify(title, body, url, f"http, Book it, {reply}, method=POST, body=book, clear=true")

    def poll():
        with urllib.request.urlopen(f"{reply}/json?poll=1&since=all", timeout=10) as res:
            return read_answer(res.read().decode())

    end = time.monotonic() + ASK_SECONDS
    while time.monotonic() < end:
        await asyncio.sleep(5)
        try:
            if await asyncio.to_thread(poll):
                return True
        except (OSError, ValueError) as e:
            log(f"couldn't check for an answer: {e}")
    return False


def seat_points(rows, ys, block, rect, size):
    """Page (x, y) to click for each seat of a good block. rect = canvas {x, y, width, height} on the page, size = (w, h) in canvas pixels."""
    row, together, start = block
    sx, sy = rect["width"] / size[0], rect["height"] / size[1]
    return [(rect["x"] + x * sx, rect["y"] + ys[row - 1] * sy) for x, _ in rows[row - 1][start:start + together]]


def voucher_added(old, new):
    """Was a (different) voucher saved? Then seats already alerted about are worth another look, to book them."""
    code = new.get("booking", {}).get("gv_code")
    return bool(code) and code != old.get("booking", {}).get("gv_code")


def spend_voucher():
    """The code is single use: forget it once Pay Now was pressed, so no second show is bought with it."""
    CFG["booking"]["gv_code"] = ""
    cfg = json.loads(CFG_PATH.read_text())
    cfg["booking"]["gv_code"] = ""
    CFG_PATH.with_name(CFG_PATH.name + ".tmp").write_text(json.dumps(cfg, indent=2))
    CFG_PATH.with_name(CFG_PATH.name + ".tmp").replace(CFG_PATH)


class Refused(Exception):
    """BookMyShow wouldn't hold the seat (someone was faster, or the cinema blocks it). Another seat may still work."""


def can_book(together):
    b = CFG.get("booking", {})
    asks = b.get("auto") or NOTIFY.get("ntfy_topic")  # asking first needs somewhere to ask
    return bool(b.get("gv_code") and b.get("email") and b.get("phone") and asks) and together <= 6  # BMS sells at most 6 a go


async def hold(page, sw, together, avoid):
    """From the seat map to the payment page: picks the first good block not in `avoid` and returns it, now held for us.
    Raises Refused (with the block as .block) if BMS says no."""
    await page.fill("input[type=range]", str(together), timeout=15000)  # the "how many seats" slider
    await page.click("text=Select Seats", timeout=5000)
    try:  # shown top right; BMS starts at 2
        await page.locator(f"text=/^\\s*{together} Tickets?\\s*$/").first.wait_for(timeout=5000)
    except Exception:
        raise RuntimeError(f"the page didn't switch to {together} ticket(s)")
    await page.wait_for_timeout(1000)
    ys = []
    w, h, b64 = await page.evaluate(CANVAS_JS)
    import base64
    rows = find_seats(base64.b64decode(b64), w, h, ys)
    blocks = good_blocks(without(rows, avoid), sw.get("back_fraction", 0.6), sw.get("middle_fraction", 0.5), together)
    if not blocks:
        raise RuntimeError("no good seats left")
    rect = await page.evaluate("(() => { const c = [...document.querySelectorAll('canvas')].sort((a, b) => b.width - a.width)[0]; const r = c.getBoundingClientRect(); return {x: r.x, y: r.y, width: r.width, height: r.height}; })()")
    pay = page.locator("text=/Pay\\s*₹/").first
    for x, y in seat_points(rows, ys, blocks[0], rect, (w, h)):
        await page.mouse.click(x, y)
        try:
            await pay.wait_for(timeout=1500)
            break  # BMS selects the rest by itself on some maps
        except Exception:
            pass
    else:
        raise RuntimeError("the Pay button never appeared")
    await pay.click(timeout=5000)
    sorry = page.locator("text=Something is not right").first
    accept, skip = page.locator('text="Accept"').first, page.locator('text="Skip"').first
    order = page.locator("text=/^(Contact Details|Payment options)$/").first
    for button in (accept, skip):  # cinema terms, then the food page
        await button.or_(sorry).or_(order).first.wait_for(timeout=15000)
        if await sorry.count():
            e = Refused(refusal(await page.inner_text("body")))
            e.block = blocks[0]
            raise e
        if await button.count():
            await page.wait_for_timeout(500)
            await button.click(timeout=8000)
    await page.wait_for_url("**/order-summary/**", timeout=15000)
    return blocks[0]


def refusal(text):
    """What BookMyShow's "Sorry! Something is not right." box says."""
    m = re.search(r"Something is not right\.?\s*(.+?)\s*(Refresh|$)", " ".join(text.split()))
    return m.group(1)[:160] if m else "no reason given"


async def book(page, sw, together, dry=False, skipped=()):
    """Buy the first good block as a guest, paying with the gift voucher saved in the dashboard.
    If BMS refuses a seat it goes for the next good one, up to 3 in all.
    booking.auto pays straight away; otherwise it asks on the phone first and returns the block if you didn't press Book it.
    `skipped` blocks are left alone.
    Any surprise stops it with an alert saying where; dry=True stops just before Pay Now (for testing)."""
    async with BOOK_LOCK:
        if not can_book(together):
            return
        b = CFG["booking"]
        step, why = "holding a seat", []
        try:
            avoid = set(skipped)
            for attempt in range(3):
                if attempt:
                    await page.goto(sw["url"], wait_until="domcontentloaded", timeout=45000)
                try:
                    block = await hold(page, sw, together, avoid)
                    break
                except Refused as e:
                    log(f"seat refused (row {e.block[0]} from the back): {e}")
                    why.append(f"BookMyShow refused a seat in row {e.block[0]} from the back: {e}")
                    await page.screenshot(path=str(SHOTS / f"refused_{int(time.time())}.png"))
                    avoid.add(e.block)
            else:
                raise RuntimeError("3 seats refused")
            step = "filling in contact details"
            await page.wait_for_timeout(2500)
            email = page.locator('input[placeholder*="abc@gmail"]')
            if await email.count():  # BMS only asks the first time in a profile
                await email.fill(b["email"])
                await page.fill('input[placeholder*="91480"]', b["phone"])
                await page.click('text="Submit"', timeout=5000)
            step = "entering the gift voucher"
            await page.click('text="Gift Voucher"', timeout=15000)
            await page.fill('input[placeholder*="gift voucher"]', b["gv_code"])
            text = " ".join((await page.inner_text("body")).split())
            total = (re.search(r"Amount Payable\s*₹\s*[\d.,]+", text) or re.search("$", "")).group()
            seat = seat_label(text) or f"row {block[0]} from the back"
            if b["email"].lower() not in text.lower() and b["phone"] not in text:  # BMS remembers who booked last in this profile
                raise RuntimeError("the page has someone else's contact details, so the ticket would go to them")
            if dry:
                return f"ready to pay: {seat}, {total}"
            if not b.get("auto"):
                step = "waiting for your answer"
                if not await ask(f"Book this seat? {sw['name']}", f"{seat}. {total}. Tap Book it within {ASK_SECONDS // 60} minutes, or it lets the seat go.", sw["url"]):
                    log(f"no answer, letting {seat} go")
                    return block
            step = "pressing Pay Now"
            await page.click('text="Pay Now"', timeout=5000)
            spend_voucher()
            step = "reading the page after Pay Now"
            await page.wait_for_timeout(10000)
            await page.screenshot(path=str(SHOTS / f"booking_{int(time.time())}.png"))
            text = " ".join((await page.inner_text("body")).split())[:160]
            notify(f"Tried to book: {sw['name']}", f"{seat}. {total}. Page says: {text}", page.url)
        except Exception as e:
            log(f"booking stopped while {step}: {type(e).__name__}: {e}")
            try:
                await page.screenshot(path=str(SHOTS / f"booking_failed_{int(time.time())}.png"))
            except Exception:
                pass
            paid = "Check your email and BookMyShow: it may have been paid." if "Pay Now" in step else "Your voucher wasn't used."
            notify(f"Booking stopped: {sw['name']}", f"{'. '.join(why + [''])}Stopped while {step}: {str(e).splitlines()[0]}. {paid}", sw["url"])


# ---------------- lookups for the dashboard ----------------
def page_summary(state, date=None):
    """Venue name/address plus every screen and movie on a cinema page (shows on `date` only, if given)."""
    venue = next((d for d in _walk(state) if d.get("VenueName")), {})
    screens, movies = {}, {}
    for ev in _walk(state):
        if "EventCode" not in ev or not isinstance(ev.get("ShowTimes"), list):
            continue
        for st in ev["ShowTimes"]:
            if date and st.get("ShowDateCode", date) != date:
                continue
            label = st.get("Attributes") or st.get("ScreenName", "")
            sc = screens.setdefault(label, {"label": label, "screen": st.get("ScreenName", ""), "shows": 0, "movies": []})
            sc["shows"] += 1
            name = ev.get("EventName", "")
            sc["movies"] += [name] * (name not in sc["movies"])
            movies[name] = movies.get(name, 0) + 1
    return {"venue": venue.get("VenueName", ""), "address": venue.get("VenueAdd", ""),
            "screens": sorted(screens.values(), key=lambda x: -x["shows"]), "movies": movies}


async def lookup_cinema(tab, job):
    """Open the pasted cinema page for each tracked date (then without a date) and report what's there."""
    for d in job["dates"] + [""]:
        st = await load_state(tab, job["url"] + d)
        if st == "BLOCKED":
            raise RuntimeError("Cloudflare's bot check didn't clear, try again in a minute")
        if st is None:
            raise RuntimeError("couldn't read that page, check the link")
        out = page_summary(st, d or None)
        if out["screens"] or not d and out["venue"]:
            return {**out, "url": job["url"], "date": d or next((x["ShowDateCode"] for x in _walk(st) if x.get("ShowDateCode")), "")}
    raise RuntimeError("no cinema found at that link")


def _words(s):
    return re.findall(r"[a-z0-9]+", s.lower())


async def lookup_movie(new_tab, job):
    """Find which movies match the typed name at every tracked cinema on the chosen dates (pages load in parallel)."""
    q = _words(job["query"])
    cinemas = [c for c in CFG.get("cinemas", []) if c.get("enabled") is not False]

    async def load(c, d):
        tab = await new_tab()
        try:
            return c, d, await load_state(tab, c["url"] + d)
        finally:
            await tab.close()

    found, failed = {}, []
    for c, d, st in await asyncio.gather(*(load(c, d) for c in cinemas for d in job["dates"])):
        if st in (None, "BLOCKED"):
            failed.append(c["name"])
            continue
        for name, n in page_summary(st, d)["movies"].items():
            ev = found.setdefault(name, {"name": name, "match": all(w in _words(name) for w in q), "at": {}, "on_screens": 0})
            ev["at"][c["name"]] = ev["at"].get(c["name"], 0) + n
            ev["on_screens"] += len(find_shows(st, [name], None if c.get("all_screens") else c.get("screens"), d, c.get("times")))
    events = sorted(found.values(), key=lambda e: (not e["match"], -sum(e["at"].values())))
    return {"query": job["query"], "dates": job["dates"], "events": events, "failed": sorted(set(failed))}


async def jobs_loop(new_tab):
    """Answer lookups from the dashboard, one at a time, in a tab of their own."""
    while True:
        await asyncio.sleep(2)
        row = DB.execute("SELECT id, kind, input FROM jobs WHERE status = 'pending' ORDER BY id LIMIT 1").fetchone()
        if not row:
            continue
        jid, kind, inp = row
        DB.execute("UPDATE jobs SET status = 'running' WHERE id = ?", (jid,))
        tab = await new_tab() if kind == "cinema" else None
        try:
            if kind == "cinema":
                res = await lookup_cinema(tab, json.loads(inp))
            else:
                res = await lookup_movie(new_tab, json.loads(inp))
            status = "done"
        except Exception as e:
            res, status = {"error": str(e)}, "failed"
        finally:
            if tab:
                await tab.close()
        log(f"lookup {kind}: {status}")
        DB.execute("UPDATE jobs SET status = ?, result = ? WHERE id = ?", (status, json.dumps(res), jid))


def expand(cfg):
    """Turn cinemas x movies x dates into flat targets. Plain "targets" still work."""
    out = list(cfg.get("targets", []))
    for c in cfg.get("cinemas", []):
        for m in cfg.get("movies", []):
            if c.get("enabled") is False or m.get("enabled") is False:
                continue
            if m.get("cinemas") is not None and c["name"] not in m["cinemas"]:  # movie limited to some cinemas
                continue
            for d in m["dates"]:
                if d in m.get("skip", {}).get(c["name"], []):  # this date switched off at this cinema
                    continue
                out.append({
                    "name": f"{m['name']} - {c['name']} - {d[6:]}/{d[4:6]}",
                    "url": c["url"] + d,
                    "keywords": m["keywords"],
                    "screens": None if c.get("all_screens") else c.get("screens"), "times": c.get("times"),
                    "date": d, "movie": m["name"], "cinema": c["name"],
                })
    return out


async def main():
    global CFG, NOTIFY
    parallel = CFG.get("parallel_seat_checks", 4)
    async with async_playwright() as p:
        ctx = await p.chromium.launch_persistent_context(
            user_data_dir=CFG.get("profile_dir", "./browser_profile"),
            headless=CFG.get("headless", False),
            channel=CFG.get("browser_channel") or None,  # "chrome" to use installed Chrome
            viewport={"width": 1366, "height": 1800},  # tall: BMS clips the seat map to the page, which hid a big hall's front rows
            locale="en-IN",
            args=["--disable-blink-features=AutomationControlled"],
        )
        await ctx.add_init_script("Object.defineProperty(navigator,'webdriver',{get:()=>undefined})")
        tabs = {}  # one tab per cinema page, plus a pool for seat maps

        async def tab(key):
            if key not in tabs or tabs[key].is_closed():
                tabs[key] = await ctx.new_page()
            return tabs[key]

        async def load(url):
            await asyncio.sleep(random.uniform(0, 3))  # stagger so requests don't land in the same instant
            return await load_state(await tab(url), url)

        seat_states, blocked, known, loaded = {}, {}, set(), set()  # blocked: url -> rounds in a row; loaded: read OK once
        found = {}  # target name -> seat-map urls its page last showed
        sem = asyncio.Semaphore(parallel)

        async def seats(i, sw):
            async with sem:
                await check_seats(await tab(f"seat{i % parallel}"), sw, seat_states.setdefault(sw["url"], {}), False)

        jobs = asyncio.create_task(jobs_loop(ctx.new_page))  # noqa: F841 (kept alive for the whole run)
        log("Show watcher started")
        heartbeat("running")
        cfg_mtime, pruned = None, 0
        while True:
            if time.time() - pruned > 3600:  # hourly
                prune(CFG.get("keep_days", 7))
                pruned = time.time()
            if CFG_PATH.stat().st_mtime != cfg_mtime:  # config changed (e.g. from the dashboard): pick it up
                if cfg_mtime is not None:
                    try:
                        old, CFG = CFG, json.loads(CFG_PATH.read_text())
                        if voucher_added(old, CFG):
                            seat_states.clear()
                        NOTIFY = CFG.get("notify", {})
                    except ValueError as e:
                        log(f"config.json unreadable, keeping old settings: {e}")
                cfg_mtime = CFG_PATH.stat().st_mtime
                targets = expand(CFG)
                urls = list(dict.fromkeys(t["url"] for t in targets))
                lo, hi = CFG.get("interval_seconds", [10, 20])
                if CFG.get("parallel_seat_checks", 4) != parallel:  # changed on the dashboard: resize the seat-map pool
                    parallel = CFG.get("parallel_seat_checks", 4)
                    sem = asyncio.Semaphore(parallel)
                for k in [k for k in tabs if k.startswith("http") and k not in urls]:
                    await tabs.pop(k).close()  # cinema/date no longer tracked
                log(f"tracking {len(targets)} movie/cinema/date combos on {len(urls)} pages")
            if not loaded and urls:  # first round: clear Cloudflare's check in one tab before the rest load at once
                await load_state(await tab(urls[0]), urls[0])
            states = dict(zip(urls, await asyncio.gather(*(load(u) for u in urls))))
            watch = {sw["url"]: sw for sw in CFG.get("seat_watch", [])}
            for u, st in states.items():  # rounds in a row each page was blocked
                blocked[u] = blocked.get(u, 0) + 1 if st == "BLOCKED" else 0
                if blocked[u] == 3:  # not a passing check any more: tell the human
                    cinema = next(t["cinema"] for t in targets if t["url"] == u)
                    notify(f"Watcher blocked: {cinema}", "Cloudflare's bot check hasn't cleared for 3 rounds. Still retrying.", u)
            for t in targets:
                st = states[t["url"]]
                if st == "BLOCKED":
                    continue  # its shows stay in `found` from the last round it loaded
                found[t["name"]] = []
                shows = find_shows(st, t["keywords"], t.get("screens"), t["date"], t.get("times")) if st else []
                if not shows:
                    log(f"{t['name']}: no matching shows yet")
                for sh in shows:
                    u = seat_url(t["url"], sh)
                    found[t["name"]].append(u)
                    watch[u] = {"name": f"{t['movie']} - {t['cinema']} - {sh['date'][6:]}/{sh['date'][4:6]} {sh['time']} {sh['label']}", "url": u}
                    if u not in known:
                        known.add(u)
                        if t["url"] in loaded:  # page seen before, so this show was really just added
                            notify(f"New show: {watch[u]['name']}", "Just added on BookMyShow. Checking seats now.", u)
                        else:
                            log(f"show found at startup: {watch[u]['name']}")
            loaded |= {u for u, st in states.items() if st and st != "BLOCKED"}
            defaults = CFG.get("seat_defaults", {})
            await asyncio.gather(*(seats(i, {**defaults, **sw}) for i, sw in enumerate(watch.values())))
            heartbeat(round_done=True, watching=[*watch, *(u for t in targets for u in found.get(t["name"], []))])
            await asyncio.sleep(random.uniform(lo, hi))


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log("stopped")
    finally:
        heartbeat("stopped")
