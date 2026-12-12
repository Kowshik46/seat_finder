#!/usr/bin/env bash
# Launches the show watcher. First run creates .venv and installs requirements.
# Keeps the laptop awake while running and restarts the watcher if it crashes. Ctrl+C twice to stop.
cd "$(dirname "$(readlink -f "$0")")"
[ -x .venv/bin/python ] || { python3 -m venv .venv && .venv/bin/pip install -q -r requirements.txt; } || exit 1
exec systemd-inhibit --what=sleep:idle --who="Show watcher" --why="Watching for tickets" bash -c '
  while true; do
    .venv/bin/python watcher.py "${1:-config.json}" && break
    echo "Watcher stopped unexpectedly, restarting in 30s (Ctrl+C to quit)..."; sleep 30 || break
  done' _ "$@"
