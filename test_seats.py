"""Self-check against real captured BookMyShow data in test_data/. Run: .venv/bin/python test_seats.py"""
import gzip
import json
import sys

sys.argv = ["x", "config.example.json"]
import watcher as w

# seat map: Prasads HDR by Barco, 17 Dec 6PM. Rows A..N, only M25-28 and N1-5, N18-24 free
wd, ht = map(int, open("test_data/seat_canvas.size").read().split())
rows = w.find_seats(gzip.open("test_data/seat_canvas.rgba.gz").read(), wd, ht)
assert [len(r) for r in rows] == [30] + [28] * 12 + [24], [len(r) for r in rows]
assert [sum(a for _, a in r) for r in rows] == [0] * 12 + [4, 12]
ys = []
assert len(w.find_seats(gzip.open("test_data/seat_canvas.rgba.gz").read(), wd, ht, ys)) == len(ys) == 14
pts = w.seat_points(rows, ys, (1, 3, 5), {"x": 10, "y": 20, "width": wd / 2, "height": ht / 2}, (wd, ht))  # booking: where to click
assert len(pts) == 3 and len({y for _, y in pts}) == 1 and pts[0][0] == 10 + rows[0][5][0] / 2 and pts[0][0] < pts[1][0] < pts[2][0]
assert w.good_blocks(rows) == []                                     # nothing good in back 60% / middle
assert len(w.good_blocks(rows, back_fraction=1, middle_fraction=1)) > 0

# cinema page data (the shows part of window.__INITIAL_STATE__): Prasads 16 Dec
state = json.load(open("test_data/prasads_20261216.json"))
dune = w.find_shows(state, ["Dune: Part Three"], ["PCX", "Barco"], "20261216")
assert [(s["time"], s["label"]) for s in dune] == [
    ("05:45 PM", "PCX Screen"), ("08:50 PM", "PCX Screen"), ("06:00 PM", "PCX HDR by BARCO"), ("08:55 PM", "PCX HDR by BARCO")]
assert w.find_shows(state, ["Dune: Part Three"], ["HDR"], "20261216")[0]["sid"] == "259228"
assert w.find_shows(state, ["Dune: Part Three"], ["PCX"], "20261217") == []   # wrong date
late = w.find_shows(state, ["Dune: Part Three"], ["PCX", "Barco"], "20261216", {"from": "20:00", "to": "21:00"})  # a cinema's time window
assert [s["time"] for s in late] == ["08:50 PM", "08:55 PM"]
def sh(sid, t, attr, screen):
    return {"SessionId": sid, "ShowTime": t, "Attributes": attr, "ScreenName": screen, "ShowDateCode": "20261217"}
midnight = {"EventName": "Doomsday", "EventCode": "ET1", "ShowTimes": [  # Prasads: four 12:05 AM shows on four screens, only one says Barco
    sh("1", "12:05 AM", "", "SCREEN 2"), sh("2", "12:05 AM", "Infinity Vision 3D/BARCO 4K LASER", "SCREEN 3"),
    sh("3", "12:05 AM", "Infinity Vision 3D", "SCREEN 1"), sh("4", "12:05 AM", "", "SCREEN 5"), sh("5", "08:00 AM", "PCX", "SCREEN 6")]}
assert [s["sid"] for s in w.find_shows(midnight, ["Doomsday"], ["Barco"], "20261217")] == ["2"]
assert [s["sid"] for s in w.find_shows(midnight, ["Doomsday"], ["Barco"], "20261217", {"from": "00:00", "to": "02:00"})] == ["2"]  # screens still apply
assert sorted(s["sid"] for s in w.find_shows(midnight, ["Doomsday"], [], "20261217", {"from": "00:00", "to": "02:00"})) == ["1", "2", "3", "4"]
assert w.in_window("12:55 AM", {"from": "00:00", "to": "02:00"}) and not w.in_window("12:55 PM", {"from": "00:00", "to": "02:00"})
assert w.in_window("01:00 AM", {"from": "22:00", "to": "02:00"}) and w.in_window("11:30 PM", {"from": "22:00", "to": "02:00"}) and not w.in_window("03:00 AM", {"from": "22:00", "to": "02:00"})
assert w.in_window("whenever", {"from": "00:00", "to": "01:00"}) and w.in_window("06:00 PM", None)
url = "https://in.bookmyshow.com/cinemas/hyderabad/prasads-multiplex-hyderabad/buytickets/PRHN/20261216"
assert w.seat_url(url, dune[2]) == "https://in.bookmyshow.com/movies/hyderabad/seat-layout/ET00526390/PRHN/259228/20261216"
# what the dashboard's "Add cinema" lookup shows
summary = w.page_summary(state, "20261216")
assert summary["venue"] == "Prasads Multiplex: Hyderabad"
assert [(s["label"], s["screen"], s["shows"]) for s in summary["screens"]] == [("PCX Screen", "SCREEN 6", 4), ("PCX HDR by BARCO", "SCREEN 4", 2)]

# AAA 13 Dec: LED screen is "LED SCREEN DOLBY ATMOS" / SCREEN 2
aaa = json.load(open("test_data/aaa_20261213.json"))
led = w.find_shows(aaa, ["Train", "Alias Rukmini", "AOT", "Idupu", "Vrushakarma"], ["LED SCREEN"], "20261213")
assert led and all(s["label"] == "LED SCREEN DOLBY ATMOS" for s in led), led

# good blocks on a synthetic hall: 20 seats a row, 5 rows, back row first
row = lambda free: [(x * 10, x in free) for x in range(20)]
hall = lambda back: [row(back)] + [row(set())] * 4
assert w.good_blocks(hall({8, 9, 10})) == [(1, 2, 8)]              # 3 together = one block, not two overlapping
assert w.good_blocks(hall({8, 10})) == []                           # free but not next to each other
assert w.good_blocks(hall({1, 2})) == []                            # together but on the edge
assert w.good_blocks([row(set())] * 4 + [row({9, 10})]) == []       # together but in the front row
# a different pair opening up while the count stays the same is still new (what check_seats alerts on)
assert set(w.good_blocks(hall({11, 12}))) - set(w.good_blocks(hall({8, 9}))) == {(1, 2, 11)}

# switched-off cinemas/movies are skipped
cfg = {"cinemas": [{"name": "A", "url": "u/"}, {"name": "B", "url": "v/", "enabled": False}],
       "movies": [{"name": "M", "keywords": ["m"], "dates": ["20261216"]}, {"name": "N", "keywords": ["n"], "dates": ["1"], "enabled": False}]}
assert [t["name"] for t in w.expand(cfg)] == ["M - A - 16/12"]
# a movie can be limited to some cinemas (no "cinemas" key = all of them)
cfg = {"cinemas": [{"name": "A", "url": "u/"}, {"name": "B", "url": "v/"}],
       "movies": [{"name": "M", "keywords": ["m"], "dates": ["20261216"], "cinemas": ["B"]}, {"name": "N", "keywords": ["n"], "dates": ["20261217"]}]}
assert [t["name"] for t in w.expand(cfg)] == ["N - A - 17/12", "M - B - 16/12", "N - B - 17/12"]
# one date can be switched off at one cinema
cfg["movies"] = [{"name": "M", "keywords": ["m"], "dates": ["20261216", "20261217"], "skip": {"A": ["20261216"]}}]
assert [t["name"] for t in w.expand(cfg)] == ["M - A - 17/12", "M - B - 16/12", "M - B - 17/12"]
# "All screens" on a cinema drops its screen filter but keeps the words
cfg["cinemas"][0].update(screens=["HDR"], all_screens=True); cfg["cinemas"][1]["screens"] = ["HDR"]
assert [t["screens"] for t in w.expand(cfg)] == [None, ["HDR"], ["HDR"]]
# old seat checks and log lines are cleaned up, alerts and recent rows stay
w.DB = __import__("sqlite3").connect(":memory:", isolation_level=None)
w.DB.executescript("CREATE TABLE seats (ts TEXT, name TEXT, url TEXT, status TEXT, free INT, good INT);"
                   "CREATE TABLE logs (ts TEXT, msg TEXT); CREATE TABLE jobs (id INTEGER PRIMARY KEY, ts TEXT, kind TEXT, input TEXT, status TEXT, result TEXT);"
                   "INSERT INTO seats VALUES ('2020-01-01 00:00:00','a','u','sold out',0,0), (datetime('now','localtime'),'a','u','sold out',0,0);"
                   "INSERT INTO logs VALUES ('2020-01-01 00:00:00','old line'), ('2020-01-01 00:00:00','ALERT: Good seats | x'), (datetime('now','localtime'),'new');")
w.prune(7)
assert w.DB.execute("SELECT COUNT(*) FROM seats").fetchone()[0] == 1
# the heartbeat records which seat maps the last round watched (the dashboard shows only those)
w.DB.execute("CREATE TABLE heartbeat (id INTEGER PRIMARY KEY, pid INT, started TEXT, last_round TEXT, rounds INT, status TEXT, watching TEXT)")
w.heartbeat("running"); w.heartbeat(round_done=True, watching=["u1", "u2"])
assert w.DB.execute("SELECT rounds, watching FROM heartbeat").fetchone() == (1, '["u1", "u2"]')
assert [m for m, in w.DB.execute("SELECT msg FROM logs WHERE msg != 'new' AND msg NOT LIKE 'cleaned%'")] == ["ALERT: Good seats | x"]
# dashboard Settings: round-trip into config.json fields, and bad values are refused
import dashboard as d
c = {"seat_defaults": {"together": 2}, "notify": {"ntfy_topic": "t", "email": {"user": "keep"}}}
s = {**d.settings(c), "together": 3, "back": 70, "wait_min": 12, "wait_max": 25, "parallel": 6, "keep_days": 3, "ntfy_topic": "new-topic"}
d.apply_settings(c, s)
assert c["seat_defaults"] == {"together": 3, "back_fraction": 0.7, "middle_fraction": 0.5} and c["interval_seconds"] == [12, 25]
assert c["parallel_seat_checks"] == 6 and c["keep_days"] == 3 and c["notify"] == {"ntfy_topic": "new-topic", "email": {"user": "keep"}}
assert d.settings(c) == s
# saving keeps switched-off cells, and drops unknown cinemas and dates
import json, tempfile
with tempfile.TemporaryDirectory() as tmp:
    d.CONFIG = tmp + "/config.json"
    open(d.CONFIG, "w").write("{}")
    d.save_tracking({"cinemas": [{"name": "A", "url": "https://in.bookmyshow.com/cinemas/c/s/buytickets/AB/"}],
                     "movies": [{"name": "M", "keywords": [], "dates": ["20261216"],
                                 "skip": {"A": ["20261216", "20261230"], "Gone": ["20261216"]}}]})
    assert json.load(open(d.CONFIG))["movies"][0]["skip"] == {"A": ["20261216"]}
d.apply_settings(json.loads(json.dumps(c)), {**s, "wait_min": 1, "wait_max": 5})  # a 1 s pause is allowed
for bad in ({"together": 0}, {"back": 101}, {"wait_min": 0}, {"wait_min": 30, "wait_max": 20}, {"parallel": 2.5}, {"keep_days": True}, {"ntfy_topic": "a b"},
            {"email": "nope"}, {"phone": "+917095221880"}, {"gv_code": "ABC123XYZ", "email": "a@b.co"},
            {"gv_code": "ABC123XYZ"}, {"gv_code": "bad code!", "email": "a@b.co", "phone": "7095221880"},
            {"gv_code": "ABC123XYZ", "email": "a@b.co", "phone": "123"}):  # a voucher needs email + 10 digit phone
    try:
        d.apply_settings({}, {**s, **bad})
        raise AssertionError(f"accepted {bad}")
    except ValueError:
        pass
cfg = {}
d.apply_settings(cfg, {**s, "gv_code": "ABC123XYZ", "email": "a@b.co", "phone": "7095221880"})
assert cfg["booking"] == {"gv_code": "ABC123XYZ", "email": "a@b.co", "phone": "7095221880", "auto": False}
d.apply_settings(cfg, {**s, "gv_code": ""})  # empty code = alerts only, no contact needed
assert not cfg["booking"]["gv_code"]
for bad in ({"from": "00:00"}, {"from": "25:00", "to": "01:00"}, {"from": "0:00", "to": "1:00"}, "late"):
    try:
        d._times(bad)
        raise AssertionError(f"accepted {bad}")
    except ValueError:
        pass
assert d._times({"from": "00:00", "to": "02:00"}) == {"from": "00:00", "to": "02:00"} and d._times(None) is None
with tempfile.TemporaryDirectory() as tmp:  # times survive a save, and no window means no key
    d.CONFIG = f"{tmp}/c.json"
    open(d.CONFIG, "w").write("{}")
    mv = [{"name": "M", "keywords": [], "dates": ["20261217"]}]
    d.save_tracking({"cinemas": [{"name": "A", "url": "https://in.bookmyshow.com/cinemas/c/s/buytickets/AB/", "times": {"from": "00:00", "to": "02:00"}, "all_screens": True},
                                 {"name": "B", "url": "https://in.bookmyshow.com/cinemas/c/s/buytickets/CD/"}], "movies": mv})
    saved = json.load(open(d.CONFIG))["cinemas"]
    assert saved[0]["times"] == {"from": "00:00", "to": "02:00"} and "times" not in saved[1]
    assert saved[0]["all_screens"] is True and "all_screens" not in saved[1]
    assert [t["times"] for t in w.expand({**json.load(open(d.CONFIG))})] == [{"from": "00:00", "to": "02:00"}, None]
# saving a voucher re-checks seats already alerted about; clearing it or saving other settings doesn't
bk = lambda code: {"booking": {"gv_code": code}}
assert w.voucher_added({}, bk("ABC123")) and w.voucher_added(bk("OLD123"), bk("ABC123"))
assert not w.voucher_added(bk("ABC123"), bk("ABC123")) and not w.voucher_added(bk("ABC123"), bk("")) and not w.voucher_added({}, {})
# asking before paying: the seat's name on the order page, and the answer from the notification's buttons
assert w.seat_label("M-Ticket Telugu (2D) GOLD - B21 ALLU Cinemas: Kokapet (SCREEN 4)") == "GOLD - B21"
assert w.seat_label("English (2D) DIRECTOR CHOICE - J14, J15 ALLU") == "DIRECTOR CHOICE - J14, J15" and w.seat_label("Payment options") == ""
assert not w.read_answer("") and not w.read_answer('{"event":"open"}\n{"event":"message","message":"hello"}\n')
assert w.read_answer('{"event":"open"}\n{"event":"message","message":"book"}\n')
w.CFG, w.NOTIFY, full = {"booking": {"gv_code": "ABC123", "email": "a@b.co", "phone": "7095221880"}}, {"ntfy_topic": "t"}, w.CFG
assert w.can_book(1) and not w.can_book(7)
w.NOTIFY = {}
assert not w.can_book(1)  # would have to ask, but has nowhere to
w.CFG["booking"]["auto"] = True
assert w.can_book(1)
w.CFG = full
for v, want in ((True, True), (False, False), ("yes", False)):  # the dashboard's "Book without asking" switch
    out = json.loads(json.dumps(c))
    d.apply_settings(out, {**s, "auto": v})
    assert out["booking"]["auto"] is want and d.settings(out)["auto"] is want
# a refused or skipped seat: its neighbour is offered instead, and BookMyShow's reason is readable
row = [[(x, x in (4, 5)) for x in range(10)]]
assert w.good_blocks(row, 1, 1, 1) == [(1, 1, 4)] and w.good_blocks(w.without(row, {(1, 1, 4)}), 1, 1, 1) == [(1, 1, 5)]
assert w.good_blocks(w.without(row, {(1, 1, 4), (1, 1, 5)}), 1, 1, 1) == [] and w.without(row, ()) == row
assert w.refusal("1 Ticket\nSorry! Something is not right.\nSorry! These seats are no longer available. (#3)\n\nRefresh") == "Sorry! These seats are no longer available. (#3)"
print("ok")
