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

### 1. What you need

- **Python 3.10 or newer** (`python3 --version`)
- **Google Chrome**, the normal desktop app. The watcher drives your installed Chrome, so there's no separate browser download.
- A computer that stays on while you're watching: plugged in, with the lid open or set not to sleep on close.

`run.sh` is for Linux. On macOS or Windows, see [Without run.sh](#without-runsh) below.

### 2. Get the code

```bash
git clone https://github.com/Kowshik46/seat_finder.git
cd seat_finder
```

### 3. Set up phone alerts

1. Install the **ntfy** app ([Android](https://play.google.com/store/apps/details?id=io.heckel.ntfy), [iPhone](https://apps.apple.com/app/ntfy/id1625396347)). It's free and needs no account.
2. In the app, tap **+** and subscribe to a topic name that's long and random, like `seats-7f3k9q2x`. Anyone who knows the name can read your alerts, so don't use something guessable.
3. Check it reaches your phone:

   ```bash
   curl -d "test from the watcher" ntfy.sh/seats-7f3k9q2x
   ```

### 4. Say what to watch

```bash
cp config.example.json config.json
```

Open `config.json` and set:

- `notify.ntfy_topic`: your topic name from step 3
- `cinemas`: for each one, a name, the link to its BookMyShow page, and the screens you want ([how to get the link](#configjson))
- `movies`: the name, title keywords and dates (`YYYYMMDD`)

You can keep it rough. Once it's running, the dashboard can add, remove and switch off cinemas and movies for you.

### 5. Start the watcher

```bash
./run.sh
```

The first run creates `.venv` and installs Playwright, which takes about a minute. Then:

- **A Chrome window opens. That's the watcher, so leave it alone.** It has to be a real, visible Chrome, because BookMyShow sits behind Cloudflare and headless browsers get blocked. Minimising it is fine.
- Every 30 to 50 seconds it loads your cinema pages, then each matching show's seat map. The terminal prints one line per show, such as `Dune 3 - Prasads - 16/12 06:00 PM PCX HDR by BARCO: sold out`.
- It keeps the computer awake and restarts the watcher if it crashes. Press **Ctrl+C** twice to stop it.

### 6. Open the dashboard

In a second terminal, in the same folder:

```bash
python3 dashboard.py
```

Then open **http://localhost:8050**. It only listens on your own machine. To add a password anyway, put one in a file called `dashboard_password` next to `dashboard.py` and restart the dashboard.

### 7. Check it works (optional)

```bash
.venv/bin/python test_seats.py    # prints "ok"
```

This runs the seat-map reader and show parser against real captured pages, without touching the internet.

### Without run.sh

On macOS or Windows, or anywhere without `systemd-inhibit`:

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt        # Windows: .venv\Scripts\pip ...
.venv/bin/python watcher.py config.json          # Windows: .venv\Scripts\python ...
```

Stop the computer from sleeping yourself, for example with `caffeinate -i` on macOS.

### If something goes wrong

| What you see | What to do |
| --- | --- |
| Phone alert **"Watcher blocked"** | Cloudflare's "verify you are human" page didn't clear for 3 rounds. Click it once in the watcher's Chrome window. |
| **"no matching shows yet"** in the log | Nothing on that date matches your keywords and screens. Check the screen words against the names on the cinema page, or use **Add cinema** on the dashboard to see the exact names. |
| Chrome crashes at start with a GLib / GSettings error | You started it from a Snap app's terminal, such as VS Code installed as a Snap. The watcher cleans that up itself; if it still happens, run it from a normal terminal. |
| Dashboard says **Stopped** or **Crashed** | The watcher isn't running. Start `./run.sh` again. |
| Dashboard says **Stuck** | No round has finished in 10 minutes. Look at the terminal running the watcher. |

It creates these files in the folder, all git-ignored:

- `watcher.db`: every check, alert and log line
- `browser_profile/`: the watcher's Chrome profile, which keeps the Cloudflare cookie
- `shots/`: a screenshot of each seat map that triggered an alert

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
