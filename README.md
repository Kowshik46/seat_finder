# Seat Finder

[![test](https://github.com/Kowshik46/seat_finder/actions/workflows/test.yml/badge.svg)](https://github.com/Kowshik46/seat_finder/actions/workflows/test.yml) [![MIT license](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

**Get a phone alert when good seats open up for a sold-out show on BookMyShow.**

Premium screens (IMAX, PCX, Dolby, HDR by Barco) sell out in minutes. After that, seats come back a few at a time as cinemas release blocked rows and people cancel. Seat Finder watches those shows and only alerts you about seats worth having: **back rows, middle of the row, next to each other**. Tap the alert and you land on the seat map.

![Dashboard](docs/dashboard.png)

## How it works

```mermaid
flowchart LR
  A[Cinema pages<br/>every 10–20 s] --> B[Your movies on<br/>your screens & dates]
  B --> C[Read each<br/>seat map]
  C --> D{Good seats<br/>free?}
  D -- yes --> E[Phone alert<br/>with link]
  B -- new show --> E
```

- **Finds shows itself.** You pick cinemas, screens, movies and dates. Shows added later are picked up and alerted too.
- **Reads the seat map.** BookMyShow draws seats on a canvas, so Seat Finder reads its pixels: green = free, grey = sold. It works for any hall layout.
- **"Good" is configurable.** By default: 2 seats together, in the back 60% of rows, in the middle 50% of the row.
- **Dashboard.** Shows every show's status and history, plus alerts and logs, and lets you choose what to watch. When you add a cinema or movie, it checks BookMyShow first and asks you to confirm what it found.

## Quick start

You need **Python 3.10+** and **Google Chrome**. These steps are for Linux; for macOS/Windows see [Without run.sh](#without-runsh).

```bash
git clone https://github.com/Kowshik46/seat_finder.git && cd seat_finder
cp config.example.json config.json   # 1. add your ntfy topic, cinemas, movies (see below)
./run.sh                             # 2. start watching (first run installs Playwright)
python3 dashboard.py                 # 3. in another terminal → http://localhost:8050
```

**Phone alerts:**
1. Install [ntfy](https://ntfy.sh) ([Android](https://play.google.com/store/apps/details?id=io.heckel.ntfy) / [iPhone](https://apps.apple.com/app/ntfy/id1625396347)). It's free and needs no account.
2. Subscribe to a long random topic, e.g. `seats-7f3k9q2x`. Anyone who knows the name can read it.
3. Put the same topic in `config.json` under `notify.ntfy_topic`.
4. Test it: `curl -d hi ntfy.sh/seats-7f3k9q2x`

> **A Chrome window opens: that's the watcher. Leave it open; minimizing is fine.** BookMyShow is behind Cloudflare, which blocks headless browsers, so it needs a real one. `run.sh` keeps the computer awake and restarts the watcher if it crashes. Press Ctrl+C twice to stop.

## Configure

Most settings below can also be changed in the dashboard's **Settings** section (seats together, back rows %, middle %, pause, seat maps at once, days kept, ntfy topic, auto-booking). They apply on the next round. **Send test alert** (next to the ntfy topic) pushes a message to your phone so you can check the topic.

Easiest: start with the example config and use **Add cinema** / **Add movie** on the dashboard. The watcher re-reads `config.json` every round, so changes apply within a minute without a restart.

```jsonc
{
  "cinemas": [{
    "name": "Prasads",
    "url": "https://in.bookmyshow.com/cinemas/hyderabad/prasads-multiplex-hyderabad/buytickets/PRHN/",
    "screens": ["PCX", "Barco"]          // words in the screen name; [] = every screen
  }],
  "movies": [{
    "name": "Dune 3",
    "keywords": ["Dune: Part Three"],    // matched against the title on BookMyShow
    "dates": ["20261216"],               // YYYYMMDD
    "cinemas": ["Prasads"],              // optional; leave out = every cinema
    "skip": {"Prasads": []}              // optional; dates to skip at one cinema, e.g. ["20261216"]
  }],
  "notify": { "ntfy_topic": "seats-7f3k9q2x" }
}
```

| Setting | Default | What it does |
| --- | --- | --- |
| `seat_defaults.back_fraction` | `0.6` | Share of rows, counted from the back, that count as good |
| `seat_defaults.middle_fraction` | `0.5` | Share of the row width, centred, that counts as good |
| `seat_defaults.together` | `2` | Adjacent free seats needed |
| `interval_seconds` | `[10, 20]` | Random pause between rounds |
| `parallel_seat_checks` | `4` | Seat maps opened at once |
| `keep_days` | `7` | Seat checks and log lines older than this are deleted (alerts are kept). About 0.5 MB per show per day otherwise |
| `booking.gv_code`, `booking.email`, `booking.phone` | off | Auto-booking, see below |
| `notify.callmebot_whatsapp`, `notify.email` | off | Extra alert channels besides ntfy |

**Auto-booking (optional):** in Settings, fill in **Gift voucher code**, your email and a 10 digit mobile number. When good seats appear, the watcher holds them as a guest (no BookMyShow login); if BookMyShow refuses a seat it tries the next good one. With **Book without asking** on, it books straight away. With it off, you get a "Book this seat?" alert with the seat, the total and a **Book it** button, and the seat is let go if you don't tap it within 3 minutes. It then pays with the voucher and sends an alert saying what happened. It tries once: after Pay Now the code is cleared, so a single voucher never buys a second show. If anything goes wrong earlier (seats taken, page changed) it stops before paying, tells you where, and the code stays. The voucher must cover the total, fees included. Cancellation is not available at most cinemas, so only set a code when you want the seats. Leave it empty for alerts only.

**Midnight and late shows:** each cinema on the dashboard has **Shows from / to** time boxes. Fill them (for example 00:00 to 02:00) and only shows that start in that window are watched. A window can cross midnight (22:00 to 02:00). Empty = any time. The screen filter still applies. To watch every screen at a cinema (premieres are often on several at once), turn on its **All screens** switch; the screen words are kept for later. In `config.json` it is `"times": {"from": "00:00", "to": "02:00"}` on the cinema. A new show appearing in the window sends a "New show" alert, then the seats are checked (and booked, if auto-booking is on).

**Pick exactly what to watch:** under each movie on the dashboard is a grid of cinemas and dates. Each button turns one cinema on one date on or off.

**Cinema link:** open the cinema on BookMyShow (the page listing all its showtimes) and copy the address bar. A date at the end is fine.

## Run it in the cloud

To let your laptop sleep, run it on one Google Cloud VM in Mumbai: about $2/day (e2-standard-2; Chrome needs 2 full CPUs). It runs both the watcher and the dashboard, and gets past Cloudflare fine.

```bash
gcloud auth login && gcloud config set project YOUR_PROJECT
./gcp.sh up          # create VM + deploy (~3 min); re-run to push code changes
./gcp.sh web         # public HTTPS link + password, for your phone
./gcp.sh domain show.example.com   # or your own address; `up` remembers it and tells you if DNS needs a change
./gcp.sh dashboard   # or: private dashboard at localhost:8051 over SSH
./gcp.sh status      # running? public link? when does it stop?
./gcp.sh logs        # follow the watcher
./gcp.sh stop        # pause it; everything is kept, `up` starts it again
./gcp.sh down        # copy watcher.db + config back, then delete the VM
./gcp.sh github      # one-time: start/stop/up/down buttons in GitHub Actions, e.g. from the GitHub phone app
```

The VM **stops itself after 48 hours**, so a forgotten one can't keep billing. Change this with `HOURS=72 ./gcp.sh up`; running `./gcp.sh up` again starts it back up. Don't run the laptop copy at the same time, or every alert arrives twice.

## Troubleshooting

| You see | Fix |
| --- | --- |
| Alert **"Watcher blocked"** | Cloudflare's check didn't clear for 3 rounds. Click it once in the watcher's Chrome window. |
| **"no matching shows yet"** | Nothing matches your keywords, screens and date. Use **Add cinema** to see the exact screen names. |
| Chrome crashes with a GLib / GSettings error | It was started from a Snap terminal (e.g. VS Code as a Snap). Use a normal terminal. |
| Dashboard says **Stopped**, **Crashed** or **Stuck** | The watcher isn't running, or hasn't finished a round in 10 minutes. Check its terminal. |

### Without run.sh

On macOS, Windows, or Linux without systemd:

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt      # Windows: .venv\Scripts\pip
.venv/bin/python watcher.py config.json        # Windows: .venv\Scripts\python
```

Keep the machine awake yourself, e.g. `caffeinate -i` on macOS.

## What's inside

| File | |
| --- | --- |
| `watcher.py` | Loads cinema pages in parallel and reads the show list from the page's own data. Reads each seat map's pixels into rows and seats, decides if any are good, sends alerts, and logs to `watcher.db`. |
| `dashboard.py` | Standard-library web server, one page, no dependencies. It edits `config.json`, and the watcher's browser answers its lookups. A `dashboard_password` file turns on a password. |
| `gcp.sh` | Cloud VM lifecycle. Runs everything as systemd services, with Chrome on a virtual screen. |
| `test_seats.py` | Offline self-check against captured pages and a real seat map. Run `.venv/bin/python test_seats.py`; it prints `ok`. |

Runtime files, all git-ignored: `config.json`, `watcher.db`, `browser_profile/` (keeps the Cloudflare cookie), `shots/` (a screenshot of each alert).

## Contributing

Issues and pull requests are welcome, especially seat maps or cinema pages that aren't read correctly. See [CONTRIBUTING.md](CONTRIBUTING.md) for setup, tests and how to add test data.

## Be nice

This is for watching a handful of shows for yourself. Each page is checked about as often as a person hitting refresh. Don't point it at hundreds of shows, don't use it to resell tickets, and check BookMyShow's terms first.

[MIT](LICENSE) licensed.
