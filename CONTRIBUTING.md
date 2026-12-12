# Contributing

Thanks for helping. Bug reports, fixes for new BookMyShow layouts, support for more cities or booking sites, and dashboard improvements are all welcome.

## Set up

Follow [Quick start](README.md#quick-start) to get it running against a cinema near you. Then check the offline tests pass:

```bash
.venv/bin/python test_seats.py      # prints "ok"
```

These tests use captured pages and a real seat map in `test_data/`, so they need no browser and no internet. GitHub runs them on every pull request.

## Making a change

1. Fork, then create a branch.
2. Keep the change small and focused. One fix or feature per pull request is easiest to review.
3. If you change how seats or shows are read, add a test to `test_seats.py`. Ideally use a real capture: see [Adding test data](#adding-test-data).
4. Run `test_seats.py`, and if you touched page loading or seat reading, run it against real pages too.
5. Open a pull request saying what changed and how you tested it.

## How the code is laid out

| File | Look here for |
| --- | --- |
| `watcher.py` | Finding shows (`find_shows`), reading the seat map (`find_seats`, `_cls` for the colours), deciding what's good (`good_blocks`), alerts (`notify`), the main loop (`main`), dashboard lookups (`jobs_loop`) |
| `dashboard.py` | The web server and the whole page (HTML/CSS/JS in `PAGE`) |
| `gcp.sh` | The Google Cloud VM |

Some ground rules that keep it simple to run:

- **No new dependencies without a good reason.** Playwright is the only one. The dashboard is standard-library Python and plain JavaScript, with no build step.
- **One process, one SQLite file.** The watcher writes, the dashboard reads, and they talk through `config.json` and the `jobs` table.
- **A visible browser.** BookMyShow is behind Cloudflare and blocks headless Chrome. Keep `headless: false` as the default.

## Adding test data

When a seat map or cinema page isn't read correctly, a capture of it is the most useful thing you can add.

- **A cinema page:** save only the show data, not the whole HTML. The full page contains your cookies. Run `json.dumps(window.__INITIAL_STATE__)` in the browser console, then keep only the venue and the events with their `ShowTimes`. `test_data/prasads_20261216.json` shows the shape.
- **A seat map:** run the watcher's `CANVAS_JS` on the seat-layout page and save the pixels gzipped, like `test_data/seat_canvas.rgba.gz` with its `.size` file.

Before you commit a capture, check it for cookies, tokens, phone numbers and emails.

## Be kind to BookMyShow

Don't lower the polling interval much below the default, and don't add features for bulk watching or reselling. This tool exists so one person can catch a cancellation, not to compete with everyone else's bookings.
