# Seat Finder: notes for Claude

A BookMyShow seat watcher. It watches chosen cinemas and screens for chosen movies and dates. It sends a phone alert (ntfy) when good seats open up, when a new show appears, or when it keeps getting blocked. A small web dashboard shows what it sees and lets you change what it tracks. It runs on a laptop (`./run.sh`) or on a throwaway Google Cloud VM (`./gcp.sh`).

Repo: github.com/Kowshik46/seat_finder, MIT licence. Python 3 standard library, plus Playwright and nothing else.

## Files

| File | What it is |
|---|---|
| `watcher.py` | The watcher: browser, show finding, seat-map reading, alerts, SQLite writes, lookup jobs |
| `dashboard.py` | Dashboard on stdlib `http.server`: HTML, CSS and JS inline in one file, a JSON API, and config editing |
| `gcp.sh` | Manages the VM from the laptop: `up`, `dashboard`, `web`, `link`, `status`, `logs`, `ssh`, `down` |
| `run.sh` | Local launcher: creates `.venv`, keeps the laptop awake, restarts the watcher if it crashes |
| `test_seats.py` | Offline tests: plain asserts, prints `ok`. No browser and no network |
| `test_data/` | Captured `__INITIAL_STATE__` JSON (cookies removed) and a real seat-map canvas (`seat_canvas.rgba.gz` and `.size`) |
| `config.example.json` | Template. The real `config.json` is gitignored |
| `.github/` | CI (`test.yml`), issue templates, PR template |

## Commands

```bash
python test_seats.py                                              # must print "ok"
python -m py_compile watcher.py dashboard.py && bash -n gcp.sh run.sh   # same as CI
./run.sh                                                          # local watcher (headed Chrome window)
.venv/bin/python dashboard.py watcher.db                          # local dashboard on :8050 (PORT env to change)
./gcp.sh up                                                       # create or start the VM and deploy; re-run to push code
```

## How it works

### The browser
- Playwright drives a real Chrome (`browser_channel: chrome`) with a persistent profile in `browser_profile/`.
- It runs **headed** with `--disable-blink-features=AutomationControlled`. Cloudflare blocks headless Chrome, so never switch to headless. On the VM, Xvfb provides the screen.
- `load_state` waits up to about 20s for Cloudflare's "Just a moment" or "Verifying" page to clear before it reports BLOCKED.

### Reading pages
- Show data comes from `window.__INITIAL_STATE__` and not from the DOM.
- `_walk` finds the objects that have `EventName`, `EventCode` and `ShowTimes` (with `SessionId`, `ShowTime`, `Attributes`, `ScreenName`, `ShowDateCode`), plus `VenueName` and `VenueAdd`.
- Cinema page URL: `.../buytickets/<CODE>/<YYYYMMDD>`. `seat_url()` builds the seat-layout URL for a show.

### Seats
- `find_seats` reads the seat-map **canvas pixels** and sorts each seat into free, sold or other by colour (`_cls`), grouped into rows.
- If fewer than 20 seats are recognised, the map is logged as "seat map unreadable" and a screenshot goes to `shots/`.

### Good seats
- `good_blocks(rows, back_fraction, middle_fraction, together)` returns `(row_from_back, together, first_seat_index)` for every run of free seats that is in the back 60% of rows, inside the middle 50% of the row, and at least `together` seats long.
- The `run == together` check is correct: a run of 3 or more seats still yields blocks. An external review claimed otherwise; the tests disprove it. Don't "fix" it.

### Alerts
- Good-seat alerts fire only for block signatures not seen in the last check (`state["seen"]`), so the same seats never alert twice.
- A BLOCKED alert fires once a URL has been blocked **3 rounds in a row**. Single blocks are normal on a fresh profile.

### Each round
- The watcher re-reads `config.json` every round when its modification time changes. Edits from the dashboard apply without a restart, and tabs for removed cinemas or dates are closed.
- The first round loads one page alone to warm up the profile, then loads pages in parallel (`parallel_seat_checks`).
- A cinema's optional `times` (`{from, to}`, 24 h, may cross midnight) is applied in `find_shows` via `in_window`: only shows starting in the window are watched. The `screens` filter still applies with a window (it used to be ignored, which watched non-HDR Prasads shows); untick all screens for every screen. Unknown time formats pass the filter.
- A cinema's `all_screens: true` (dashboard switch "All screens") makes `expand` pass no screen filter, keeping the typed words for later.
- `expand(cfg)` turns the config into (cinema, movie, date) checks. It skips entries with `enabled: false`, and skips a cinema that isn't in a movie's `cinemas` list when that list exists. No list means all cinemas. A movie's `skip` (`{cinema: [dates]}`) switches single dates off at one cinema; the dashboard's grid edits both.

### Auto-booking
- `book()` runs right after a good-seat alert, in the same tab, only if `booking.gv_code`, `email` and `phone` are all set in config.json (the dashboard's Settings > Auto-booking).
- Guest flow, tested live: seat slider (`input[type=range]`, not `#quantity-N`: the slider covers the buttons) > Select Seats > click the block's seats (`seat_points` turns canvas pixels into page coordinates) > Pay > Accept terms > Skip food > contact form (only first time in a profile) > Gift Voucher tab > ask on the phone (unless `auto`) > Pay Now.
- `booking.auto` (dashboard switch "Book without asking"): on = pays straight away. Off = `ask()` pushes "Book this seat?" with a Book it button and lets the seat go if it isn't pressed within `ASK_SECONDS` (180; BMS still held the seat after 190s when tested). The button posts to a random one-off ntfy topic that `ask()` polls. The switch is read with the config before each round, never mid-booking. Seats let go are in `state["skipped"]` until a new voucher is saved or the watcher restarts. The whole round waits while it asks.
- BMS can refuse to hold a seat ("no longer available", "theatre reserves the right of sale"). `hold()` raises `Refused`, and `book()` tries the next good seat, up to 3. With booking on, `check_seats` goes straight to `book()` without the "Good seats" alert, to save seconds.
- Before paying, it checks the page shows the configured email or phone: BMS remembers the last contact details used in a browser profile.
- The gift card balance page is behind reCAPTCHA, so the dashboard only links to it ("Check balance" also copies the code). Don't automate it.
- The browser page is 1800px tall: BMS clips the seat map to the page, which hid the front rows of big halls.
- One booking at a time (`BOOK_LOCK`). After Pay Now `spend_voucher()` clears the code in config.json: a voucher is single use. Any failure before Pay Now alerts with the step and keeps the code.
- `CANVAS_JS` ignores canvases under half the widest one: the minimap that appears after Select Seats broke row detection.
- What the page shows after Pay Now was never seen (no real voucher at build time). The alert quotes the page text and a screenshot goes to `shots/booking_*.png`.
- `dry=True` stops just before Pay Now. Use it to test the flow with a made-up code.
- The dashboard's `/test-alert` POST sends a test message to the saved ntfy topic.

### Lookups (add a cinema or movie from the dashboard)
- The dashboard inserts a row into `jobs`. `jobs_loop` polls the table every 2s.
- `lookup_cinema` returns the venue, address and screens.
- `lookup_movie` loads every enabled cinema and date in parallel and matches movie names by words. A lookup takes about 16s on an e2-standard-2.
- The user confirms the result before it is saved. Nothing is saved on a guess.

### Database
`watcher.db` (SQLite) has these tables:
- `logs`: alerts are rows whose `msg` starts with `ALERT:`.
- `seats`: one row per seat check. Indexed by `url`.
- `heartbeat`: a single row.
- `jobs`: the lookup queue.

`prune(keep_days)` runs hourly. It deletes seat rows, non-alert logs and jobs older than `keep_days` (default 7). Each show adds about 0.5 MB a day.

## Dashboard rules
- One file, no build step and no JS framework. Keep it that way.
- Design: graphite neutrals with one amber accent; green for good and red for sold. Show cards look like ticket stubs. Icons are Lucide inline SVGs. Fonts are system fonts plus a monospace font. Light and dark themes: `data-theme` on <html>, set before first paint from localStorage or the device, flipped by the header sun/moon button.
- Don't add gradients, glows, emoji or uppercase tracked labels.
- Layout is one column of collapsible `<details class="sec">` sections in this order: Tracking (Movies and Cinemas side by side), Settings (closed by default; `settings()`/`apply_settings()` map it to config.json and validate ranges), Shows, Alerts, then Log (closed by default). Open or closed state is saved in localStorage as `open:<id>`.
- `q()` is read-only; `write()` is for the few mutations.
- POST endpoints (`/config`, `/lookup`, `/alerts`) require `Content-Type: application/json`. This is the CSRF guard; keep it.
- `save_tracking` validates everything: names, BMS-only URLs (`cinema_url`), no duplicates, and movie `cinemas` that exist. It writes the file atomically.
- Optional HTTP basic auth: the password comes from the `dashboard_password` file. It is compared with `hmac.compare_digest`, and a failed attempt waits 1s.
- The dashboard reloads itself when `dashboard.py` changes.

## GCP VM (`gcp.sh`)
- Defaults: `show-watcher`, e2-standard-2, asia-south1-a, Debian 12, 20 GB disk. An e2-medium is too slow for Chrome: load average 16 and lookups over 60s.
- The VM runs with `--max-run-duration 48h --instance-termination-action STOP`, so it stops itself. `up` starts it again and resets the timer (`vm_stop_at`).
- Services are systemd units: `show-watcher` (xvfb-run), `show-dashboard` and `show-web` (cloudflared).
- `up` copies the code. It copies `config.json` **only on the first deploy**, because the dashboard edits the VM's copy after that.
- To reach the dashboard:
  - `./gcp.sh dashboard` opens an SSH tunnel to localhost:8051. Nothing is public.
  - `./gcp.sh web` gives a Cloudflare quick-tunnel link plus a password, for phones. A local gitignored `dashboard_password` file sets the password (copied to the VM); otherwise a random one is made. The link changes when the VM restarts; `./gcp.sh link` shows it again.
  - `./gcp.sh domain NAME` uses your own domain instead. The name is saved to a gitignored `dashboard_domain` file, so every `up` sets it up again. Caddy is only started once DNS points at the VM (otherwise it prints the A record to add and stops), because failed certificate attempts hit Let's Encrypt's limit of 5 an hour per name. It promotes the VM's IP to a fixed one (`<vm>-ip`) and opens 80/443 (firewall rule `<vm>-https`, by network tag). Caddy then serves the dashboard with Let's Encrypt HTTPS, and the cloudflared link is switched off. You add a DNS A record once. `down` releases the fixed IP, so a new VM needs the record updated.
  - Tailscale was tried and dropped. Don't suggest it.
- `down` copies `watcher-<vm>.db` back, replaces the local `config.json` with the VM's (old one kept as `config-before-down.json`), then **deletes** the VM.
  - It asks first; `-y` skips the question.
  - Only run it when the user asks.
- `down` stops without deleting if copying the database or config fails.
- The script ends with `esac; exit` on one line. Bash reads a script as it runs, and once it ran stray `down` code after `gcp.sh` was edited mid-run, which deleted the VM. Don't edit gcp.sh while it's running.
- Phone buttons: `.github/workflows/vm.yml` runs only on workflow_dispatch (status, up, stop, save, domain, down with a really_delete tick box) and never on a push.
  - It logs in to Google without a stored key, using Workload Identity Federation. `./gcp.sh github` creates the `vm-buttons` service account (compute.admin and serviceAccountUser on this project) and a pool/provider that trusts only this repo's main branch. It prints the repo variables to add (`GCP_PROJECT`, `GCP_SA`, `GCP_WIF_PROVIDER`, `VM_USER`, `VM_TIMEZONE`, `DASHBOARD_DOMAIN`) and the secrets (`DASHBOARD_PASSWORD`, `CONFIG_JSON`).
  - `VM_USER` makes the runner SSH in as the laptop user (`SSH_USER`/`$AT` in gcp.sh), so it uses the same `~/watcher` on the VM.
  - Actions logs are public, so `link` never prints the password when `CI` is set.
  - `down` saves the VM's config.json into the `CONFIG_JSON` secret (`save_config_secret`, via `gh secret set` with the `GH_SECRETS_TOKEN` fine-grained token), so the next VM the up button creates keeps the settings. In CI it refuses to delete if that save fails or the VM is stopped. Seat history from an Actions `down` is still lost, because the runner is thrown away.
- - `state()` treats only "was not found" as "no VM". Any other gcloud error stops the script. Example: an expired login (`gcloud auth login`) once made `down` report "no VM" while the VM was still running.

## Secrets and privacy (the repo is public)
- Never commit these files; they are gitignored:
  - `config.json` (contains the ntfy topic, which works like a password)
  - `config-*.json`
  - `*.db`
  - `watcher.log`
  - `dashboard_password`
  - `vm_stop_at`
  - `browser_profile/` (cookies)
  - `shots/`
- Test fixtures must not contain cookies or tokens. Save trimmed `__INITIAL_STATE__` JSON and not raw HTML.
- Never post the dashboard link and its password together anywhere public.

## Git
- `main` has a ruleset: no deletions or force pushes, PRs need 1 approval and the `test` check, and repository admins can bypass it. The owner pushes straight to main.
- Commit as `Kowshik46 <53108905+Kowshik46@users.noreply.github.com>`, never a personal email.
- **Never force-push.** If a push is rejected, reset or rebase onto `origin/main` and commit again.

## Style
- Keep it small: stdlib first, few files, no new dependencies, and no abstractions for a single use.
- Any logic change comes with an offline test in `test_seats.py`. Plain asserts only, no pytest fixtures.
- User-facing text (README, dashboard copy, alerts) is plain and short.
