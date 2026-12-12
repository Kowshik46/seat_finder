#!/usr/bin/env bash
# Run the watcher + dashboard on a small Google Cloud VM and manage it from your own computer.
#
#   ./gcp.sh up          create the VM (or start it again) and deploy this folder. Re-run to push code changes.
#   ./gcp.sh dashboard   open the dashboard at http://localhost:8051 through SSH (nothing is public)
#   ./gcp.sh web         public HTTPS link with a password, for your phone. ./gcp.sh link shows it again
#   ./gcp.sh status      VM state, services, when it switches itself off
#   ./gcp.sh logs        follow the watcher's log
#   ./gcp.sh ssh         shell on the VM
#   ./gcp.sh down        copy watcher.db and config.json back here, then DELETE the VM (asks first; -y to skip)
#
# The VM stops itself after HOURS (default 48) so a forgotten VM can't bill for long. `up` starts it again.
# Needs: gcloud CLI, logged in (gcloud auth login), a project with billing (gcloud config set project ...).
# Override with env vars: VM=show-watcher ZONE=asia-south1-a MACHINE=e2-standard-2 HOURS=48 PORT=8051
set -euo pipefail
cd "$(dirname "$0")"
VM=${VM:-show-watcher} ZONE=${ZONE:-asia-south1-a} MACHINE=${MACHINE:-e2-standard-2} HOURS=${HOURS:-48} PORT=${PORT:-8051}
TZ_HERE=$(timedatectl show -p Timezone --value 2>/dev/null || echo Asia/Kolkata)

remote() { gcloud compute ssh "$VM" --zone "$ZONE" --command "$1"; }
state() { gcloud compute instances describe "$VM" --zone "$ZONE" --format='value(status)' 2>/dev/null || true; }

up() {
  [ -f config.json ] || { echo "No config.json yet: cp config.example.json config.json, then edit it."; exit 1; }
  local started=
  case "$(state)" in
    "") gcloud services enable compute.googleapis.com
        gcloud compute instances create "$VM" --zone "$ZONE" --machine-type "$MACHINE" \
          --image-family debian-12 --image-project debian-cloud --boot-disk-size 20GB \
          --max-run-duration "${HOURS}h" --instance-termination-action STOP
        started=1 ;;
    RUNNING) ;;
    *) gcloud compute instances start "$VM" --zone "$ZONE"; started=1 ;;
  esac
  until remote true >/dev/null 2>&1; do echo "waiting for the VM to accept SSH..."; sleep 5; done

  echo "copying code..."
  tar czf - watcher.py dashboard.py requirements.txt | remote "mkdir -p ~/watcher && tar xzf - -C ~/watcher"
  if ! remote "test -f ~/watcher/config.json"; then  # only the first time: after that the dashboard edits the VM's copy
    gcloud compute scp config.json "$VM:~/watcher/config.json" --zone "$ZONE"
  fi
  [ -n "$started" ] && remote "date -d '+$HOURS hours' -Iseconds > ~/watcher/vm_stop_at"

  echo "setting up (first time takes ~2 minutes)..."
  gcloud compute ssh "$VM" --zone "$ZONE" --command "bash -s -- $TZ_HERE" <<'EOS'
set -e
cd ~/watcher
if ! command -v google-chrome >/dev/null; then
  export DEBIAN_FRONTEND=noninteractive
  sudo -E apt-get update -qq
  sudo -E apt-get install -y -qq python3-venv xvfb wget libatomic1 >/dev/null
  wget -q -O /tmp/chrome.deb https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb
  sudo -E apt-get install -y -qq /tmp/chrome.deb >/dev/null
fi
sudo timedatectl set-timezone "$1"  # log times match your clock
[ -d .venv ] || python3 -m venv .venv
.venv/bin/pip install -q -r requirements.txt
unit() {  # name, description, command
  sudo tee /etc/systemd/system/$1.service >/dev/null <<EOF
[Unit]
Description=$2
After=network-online.target
[Service]
User=$USER
WorkingDirectory=$HOME/watcher
ExecStart=$3
Restart=always
RestartSec=30
[Install]
WantedBy=multi-user.target
EOF
}
# Chrome must run headed to get past Cloudflare, so give it a virtual screen
unit show-watcher "Show watcher" "/usr/bin/xvfb-run -a -s \"-screen 0 1366x900x24\" $HOME/watcher/.venv/bin/python watcher.py config.json"
unit show-dashboard "Show watcher dashboard" "$HOME/watcher/.venv/bin/python dashboard.py watcher.db"
sudo systemctl daemon-reload
sudo systemctl enable -q show-watcher show-dashboard
sudo systemctl restart show-watcher show-dashboard
EOS
  echo "running. ./gcp.sh dashboard to look at it, ./gcp.sh down when you're done."
}

status() {
  local s; s=$(state)
  echo "VM $VM in $ZONE: ${s:-not created}"
  [ "$s" = RUNNING ] || return 0
  remote 'echo "watcher: $(systemctl is-active show-watcher)  dashboard: $(systemctl is-active show-dashboard)"
          echo "stops itself: $(cat ~/watcher/vm_stop_at 2>/dev/null || echo unknown)"
          journalctl -u show-watcher -n 5 --no-pager -o cat'
  if remote "systemctl is-enabled show-web" >/dev/null 2>&1; then link; fi
}

dashboard() {
  echo "Dashboard: http://localhost:$PORT   (keep this running; Ctrl+C closes the tunnel)"
  (sleep 4; xdg-open "http://localhost:$PORT" >/dev/null 2>&1 || open "http://localhost:$PORT" >/dev/null 2>&1 || true) &
  gcloud compute ssh "$VM" --zone "$ZONE" -- -N -L "$PORT:localhost:8050"
}

web() {
  # Public HTTPS link (Cloudflare quick tunnel, no account needed) + a random password on the dashboard.
  # The VM opens no ports: the tunnel connects out. The link changes when the VM restarts; ./gcp.sh link shows it.
  gcloud compute ssh "$VM" --zone "$ZONE" --command "bash -s" <<'EOS'
set -e
cd ~/watcher
if command -v tailscale >/dev/null; then sudo tailscale serve reset 2>/dev/null || true; sudo tailscale down 2>/dev/null || true; fi
[ -s dashboard_password ] || python3 -c "import secrets; print(secrets.token_urlsafe(12))" > dashboard_password
chmod 600 dashboard_password
if ! command -v cloudflared >/dev/null; then
  wget -q -O /tmp/cloudflared.deb https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64.deb
  sudo apt-get install -y -qq /tmp/cloudflared.deb >/dev/null
fi
printf '%s\n' '[Unit]' 'Description=Public link to the show watcher dashboard' 'After=network-online.target' \
  '[Service]' 'ExecStart=/usr/bin/cloudflared tunnel --no-autoupdate --url http://localhost:8050' 'Restart=always' 'RestartSec=10' \
  '[Install]' 'WantedBy=multi-user.target' | sudo tee /etc/systemd/system/show-web.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable -q show-web
sudo systemctl restart show-dashboard show-web  # dashboard re-reads the password file
echo "waiting for the link..."
for i in $(seq 30); do sleep 2; journalctl -u show-web -o cat --since "-1min" | grep -q "trycloudflare.com" && break; done
EOS
  link
}

link() {
  remote 'echo "Dashboard: $(journalctl -u show-web -o cat | grep -o "https://[a-z0-9-]*\.trycloudflare\.com" | tail -1)"
          echo "Password:  $(cat ~/watcher/dashboard_password)   (username: anything)"'
}

down() {
  local s; s=$(state)
  [ -n "$s" ] || { echo "No VM named $VM in $ZONE. Nothing to delete."; return 0; }
  if [ "${1:-}" != "-y" ]; then
    read -rp "Delete VM $VM and its disk (watcher.db and config.json are copied here first)? Type yes: " a
    [ "$a" = yes ] || { echo "Kept."; return 1; }
  fi
  if [ "$s" = RUNNING ]; then
    gcloud compute scp "$VM:~/watcher/watcher.db" "watcher-$VM.db" --zone "$ZONE" && echo "saved watcher-$VM.db"
    gcloud compute scp "$VM:~/watcher/config.json" "config-$VM.json" --zone "$ZONE" && echo "saved config-$VM.json"
  else
    echo "VM is $s, so its data isn't copied (./gcp.sh up first if you want it)."
  fi
  gcloud compute instances delete "$VM" --zone "$ZONE" --quiet
  echo "deleted. Nothing is billing any more."
}

case "${1:-}" in
  up) up ;;
  status) status ;;
  dashboard) dashboard ;;
  web) web ;;
  link) link ;;
  logs) remote "journalctl -u show-watcher -f -o cat" ;;
  ssh) gcloud compute ssh "$VM" --zone "$ZONE" ;;
  down) down "${2:-}" ;;
  *) sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//'; exit 1 ;;
esac
