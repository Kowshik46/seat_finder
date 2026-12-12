# Show watcher

Get a phone alert the moment **good seats** free up for a sold-out show on BookMyShow.

Big releases on premium screens (IMAX, PCX, Dolby, HDR by Barco) sell out in minutes, and then seats trickle back as the theatre releases blocked rows and people cancel. This watches the shows you care about, reads each seat map, and pings your phone only when there are seats worth having: **in the back rows, in the middle, next to each other**. Tap the alert and you're on the seat map.

![Dashboard](docs/dashboard.png)

## What it does

- Watches the cinemas, screens, movies and dates you pick. A cinema page lists every showtime, so new shows are found by themselves.
- Opens every matching show's seat map and reads the seats off the page (the map is drawn on a canvas, so it reads the pixels: green outline = free, grey = sold).
- Alerts you ([ntfy](https://ntfy.sh), free, no account) when:
  - **good seats** appear: by default 2 together, in the back 60% of rows, in the middle 50% of the row
  - **a new show** is added at your cinemas, on your screens
  - BookMyShow's bot check stops it
- A dashboard shows every show as a ticket with its recent history, the alerts and the log, and lets you choose what to watch. To add a cinema or movie, you type it in, the watcher looks it up on BookMyShow and shows you what it found (the cinema's real name, its screens, which movies are on), and you confirm.
- Everything is logged to SQLite (`watcher.db`).

## Run it on your computer

Needs Python 3.10+ and Google Chrome.

```bash
git clone <this repo> show-watcher && cd show-watcher
cp config.example.json config.json      # then edit it, see below
./run.sh                                # first run installs Playwright into .venv
```

In a second terminal:

```bash
python3 dashboard.py                    # http://localhost:8050
```

A Chrome window opens: that's the watcher. Leave it alone. It has to be a real, visible Chrome, because BookMyShow is behind Cloudflare and headless browsers get blocked. If a "verify you are human" check ever sticks, solve it once in that window. `run.sh` keeps the laptop awake and restarts the watcher if it crashes.

**Alerts on your phone:** install the ntfy app, subscribe to a topic with a long random name (anyone who knows the name can read it), and put the same name in `config.json` under `notify.ntfy_topic`.

## Run it in the cloud (Google Cloud)

So your laptop can sleep. One small VM in Mumbai runs both the watcher and the dashboard, about $1 a day (e2-medium). Cloudflare let it through in testing. Its first page waits a few seconds on a "Verifying…" check that passes by itself.

```bash
gcloud auth login && gcloud config set project YOUR_PROJECT
./gcp.sh up          # creates the VM and deploys (~3 min). Re-run after code changes
./gcp.sh dashboard   # dashboard at http://localhost:8051 through SSH, nothing public
./gcp.sh web         # public HTTPS link + password, for your phone (./gcp.sh link shows it again)
./gcp.sh status      # is it running, when does it stop
./gcp.sh logs        # follow the watcher
./gcp.sh down        # copies watcher.db + config back, then deletes the VM
```

The VM **stops itself after 48 hours** (`HOURS=72 ./gcp.sh up` to change), so a forgotten VM can't keep billing. `./gcp.sh up` starts it again. Stop the copy on your laptop while the VM runs, or you'll get every alert twice.

## config.json

```jsonc
{
  "cinemas": [
    { "name": "Prasads",                       // your label
      "url": "https://in.bookmyshow.com/cinemas/hyderabad/prasads-multiplex-hyderabad/buytickets/PRHN/",
      "screens": ["PCX", "Barco"] }            // words to match in the screen name; [] = every screen
  ],
  "movies": [
    { "name": "Dune 3", "keywords": ["Dune: Part Three"], "dates": ["20261216"],
      "cinemas": ["Prasads"] }                 // optional: only these cinemas (leave out = every cinema)
  ],
  "seat_defaults": { "back_fraction": 0.6, "middle_fraction": 0.5, "together": 2 },
  "interval_seconds": [30, 50],                // random pause between rounds
  "parallel_seat_checks": 4,
  "notify": { "ntfy_topic": "..." }            // also: callmebot_whatsapp, email (Gmail app password)
}
```

Every movie is watched at every cinema on each of its dates, unless you limit it with `cinemas`. Easier: use **Add cinema** / **Add movie** on the dashboard. The watcher re-reads `config.json` every round, so changes apply within a minute without a restart.

The cinema link is the page with all of a cinema's showtimes: search the cinema on BookMyShow and copy the address bar (with or without the date at the end).

## How it works

| File | What |
| --- | --- |
| `watcher.py` | The loop. Loads each cinema page in parallel, reads the show list from `window.__INITIAL_STATE__`, opens each matching seat map, reads the canvas pixels into rows and seats, decides if any are good, alerts. Also answers the dashboard's lookups. |
| `dashboard.py` | Standard-library web server + one HTML page. Reads `watcher.db`, edits `config.json`, queues lookups in a `jobs` table that the watcher's browser answers. |
| `gcp.sh` | Create, deploy, watch and delete the cloud VM. Runs both programs as systemd services, Chrome on a virtual screen (Xvfb). |
| `test_seats.py` | Self-check against real captured pages and a seat map: `.venv/bin/python test_seats.py` |

The seat map's top rows are the back of the hall (the screen is drawn at the bottom). Rows are found by scanning for horizontal bands of seat-coloured pixels, so it works for any hall layout without knowing row letters.

## Be nice

This is for watching a handful of shows for yourself. It checks each page every 30 to 50 seconds, about what a person refreshing would do. Don't point it at hundreds of shows, and don't use it to resell tickets. Check BookMyShow's terms before you run it.
