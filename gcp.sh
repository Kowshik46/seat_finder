#!/usr/bin/env bash
# Run the watcher + dashboard on a small Google Cloud VM and manage it from your own computer.
#
#   ./gcp.sh up          create the VM (or start it again) and deploy this folder. Re-run to push code changes.
#   ./gcp.sh dashboard   open the dashboard at http://localhost:8051 through SSH (nothing is public)
#   ./gcp.sh web         public HTTPS link with a password, for your phone (your own: put it in ./dashboard_password)
#   ./gcp.sh domain NAME your own address instead, e.g. show.example.com. Remembered: every `up` sets it up again
#   ./gcp.sh stop        pause the VM: everything is kept, only the disk and fixed IP bill. `up` starts it again
#   ./gcp.sh status      VM state, IP address, services, when it switches itself off
#   ./gcp.sh save        copy the VM's settings into the CONFIG_JSON GitHub secret (down does this too)
#   ./gcp.sh logs        follow the watcher's log
#   ./gcp.sh ssh         shell on the VM
#   ./gcp.sh down        copy watcher.db back and the VM's config.json over yours, then DELETE the VM (asks first; -y to skip)
#   ./gcp.sh github      one-time: let the repo's "vm" GitHub Actions workflow press these buttons from your phone
#
# The VM stops itself after HOURS (default 48) so a forgotten VM can't bill for long. `up` starts it again.
# Needs: gcloud CLI, logged in (gcloud auth login), a project with billing (gcloud config set project ...).
# Override with env vars: VM=show-watcher ZONE=asia-south1-a MACHINE=e2-standard-2 HOURS=48 PORT=8051
#   SSH_USER (login on the VM, default: yours) TZ_HERE (VM timezone, default: yours; empty = leave it)
set -euo pipefail
cd "$(dirname "$0")"
VM=${VM:-show-watcher} ZONE=${ZONE:-asia-south1-a} MACHINE=${MACHINE:-e2-standard-2} HOURS=${HOURS:-48} PORT=${PORT:-8051}
TZ_HERE=${TZ_HERE-$(timedatectl show -p Timezone --value 2>/dev/null || echo Asia/Kolkata)}
AT=${SSH_USER:+$SSH_USER@}$VM  # ssh/scp target. GitHub Actions sets SSH_USER so it uses the same home folder as your laptop

remote() { gcloud compute ssh "$AT" --zone "$ZONE" --command "$1"; }
state() {  # VM status, or empty if it doesn't exist. Any other gcloud error (expired login...) stops the script
  local out
  if out=$(gcloud compute instances describe "$VM" --zone "$ZONE" --format='value(status)' 2>&1); then echo "$out"
  elif ! grep -qE "was not found|has not been used" <<<"$out"; then echo "$out" >&2; exit 1; fi
}

up() {
  local started= s; s=$(state)
  case "$s" in
    "") [ -f config.json ] || { echo "No config.json yet: cp config.example.json config.json, then edit it."; exit 1; }
        gcloud services enable compute.googleapis.com || true  # already on in most projects; create says so if not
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
    [ -f config.json ] || { echo "The VM has no config.json and there's none here to copy."; exit 1; }
    gcloud compute scp config.json "$AT:~/watcher/config.json" --zone "$ZONE"
  fi
  [ -n "$started" ] && remote "date -d '+$HOURS hours' -Iseconds > ~/watcher/vm_stop_at"

  echo "setting up (first time takes ~2 minutes)..."
  gcloud compute ssh "$AT" --zone "$ZONE" --command "bash -s -- $TZ_HERE" <<'EOS'
set -e
cd ~/watcher
if ! command -v google-chrome >/dev/null; then
  export DEBIAN_FRONTEND=noninteractive
  sudo -E apt-get update -qq
  sudo -E apt-get install -y -qq python3-venv xvfb wget libatomic1 >/dev/null
  wget -q -O /tmp/chrome.deb https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb
  sudo -E apt-get install -y -qq /tmp/chrome.deb >/dev/null
fi
if [ -n "${1:-}" ]; then sudo timedatectl set-timezone "$1"; fi  # log times match your clock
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
  if [ -s dashboard_domain ]; then domain "$(cat dashboard_domain)"; fi
  echo "running. ./gcp.sh dashboard to look at it, ./gcp.sh down when you're done."
}

status() {
  local s; s=$(state)
  echo "VM $VM in $ZONE: ${s:-not created}"
  [ "$s" = RUNNING ] || return 0
  echo "IP: $(gcloud compute instances describe "$VM" --zone "$ZONE" --format='value(networkInterfaces[0].accessConfigs[0].natIP)')"
  remote 'echo "watcher: $(systemctl is-active show-watcher)  dashboard: $(systemctl is-active show-dashboard)"
          echo "stops itself: $(cat ~/watcher/vm_stop_at 2>/dev/null || echo unknown)"
          sudo journalctl -u show-watcher -n 5 --no-pager -o cat'
  if remote "systemctl is-enabled -q show-web || systemctl is-active -q caddy" >/dev/null 2>&1; then link; fi
}

dashboard() {
  echo "Dashboard: http://localhost:$PORT   (keep this running; Ctrl+C closes the tunnel)"
  (sleep 4; xdg-open "http://localhost:$PORT" >/dev/null 2>&1 || open "http://localhost:$PORT" >/dev/null 2>&1 || true) &
  gcloud compute ssh "$AT" --zone "$ZONE" -- -N -L "$PORT:localhost:8050"
}

send_password() {  # to choose the password, put it in a dashboard_password file here (gitignored); it's copied to the VM
  if [ -s dashboard_password ]; then gcloud compute scp dashboard_password "$AT:~/watcher/dashboard_password" --zone "$ZONE"; fi
}

web() {
  # Public HTTPS link (Cloudflare quick tunnel, no account needed) + a random password on the dashboard.
  # The VM opens no ports: the tunnel connects out. The link changes when the VM restarts; ./gcp.sh link shows it.
  send_password
  gcloud compute ssh "$AT" --zone "$ZONE" --command "bash -s" <<'EOS'
set -e
cd ~/watcher
if command -v tailscale >/dev/null; then sudo tailscale serve reset 2>/dev/null || true; sudo tailscale down 2>/dev/null || true; fi
[ -s dashboard_password ] || python3 -c "import secrets; print(secrets.token_urlsafe(12))" > dashboard_password
chmod 600 dashboard_password
if ! command -v cloudflared >/dev/null; then
  wget -q -O /tmp/cloudflared.deb https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64.deb
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq /tmp/cloudflared.deb >/dev/null
fi
printf '%s\n' '[Unit]' 'Description=Public link to the show watcher dashboard' 'After=network-online.target' \
  '[Service]' 'ExecStart=/usr/bin/cloudflared tunnel --no-autoupdate --url http://localhost:8050' 'Restart=always' 'RestartSec=10' \
  '[Install]' 'WantedBy=multi-user.target' | sudo tee /etc/systemd/system/show-web.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable -q show-web
sudo systemctl restart show-dashboard show-web  # dashboard re-reads the password file
echo "waiting for the link..."
for i in $(seq 30); do sleep 2; sudo journalctl -u show-web -o cat --since "-1min" | grep -q "trycloudflare.com" && break; done
EOS
  link
}

domain() {
  # Your own address (needs a domain you control): the VM keeps a fixed IP, ports 80/443 open to it,
  # and Caddy serves the dashboard there with a free HTTPS certificate. Replaces the random ./gcp.sh web link.
  local name=${1:?usage: ./gcp.sh domain show.example.com} region=${ZONE%-*} ip dns
  [[ $name =~ ^[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$ ]] || { echo "Not a domain name: $name"; exit 1; }
  echo "$name" > dashboard_domain  # remembered (gitignored), so ./gcp.sh up sets it up every time
  [ "$(state)" = RUNNING ] || { echo "VM isn't running: ./gcp.sh up first."; exit 1; }
  ip=$(gcloud compute instances describe "$VM" --zone "$ZONE" --format='value(networkInterfaces[0].accessConfigs[0].natIP)')
  # keep this IP across stops and starts so the DNS record stays right (./gcp.sh down releases it)
  gcloud compute addresses describe "$VM-ip" --region "$region" >/dev/null 2>&1 ||
    gcloud compute addresses create "$VM-ip" --region "$region" --addresses "$ip"
  gcloud compute firewall-rules describe "$VM-https" >/dev/null 2>&1 ||
    gcloud compute firewall-rules create "$VM-https" --allow tcp:80,tcp:443 --target-tags "$VM-https"
  gcloud compute instances add-tags "$VM" --zone "$ZONE" --tags "$VM-https"
  # Start Caddy only once DNS points here: before that every certificate attempt fails, and after
  # 5 failures in an hour Let's Encrypt refuses this name for an hour.
  dns=$(getent hosts "$name" | awk '{print $1}' || true)
  if [ "$dns" != "$ip" ]; then
    echo
    echo "DNS: $name points at ${dns:-nothing}, but this VM is $ip. At your domain's DNS settings"
    echo "     (GoDaddy: My Products > your domain > DNS) add or edit the record:  type A,  name ${name%%.*},  value $ip"
    echo "     Then run ./gcp.sh domain $name again (or ./gcp.sh up). Until then, ./gcp.sh web gives a temporary link."
    return 0
  fi
  send_password
  gcloud compute ssh "$AT" --zone "$ZONE" --command "bash -s -- $name" <<'EOS'
set -e
cd ~/watcher
[ -s dashboard_password ] || python3 -c "import secrets; print(secrets.token_urlsafe(12))" > dashboard_password
chmod 600 dashboard_password
if ! command -v caddy >/dev/null; then
  sudo apt-get update -qq
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq caddy >/dev/null
fi
printf '%s {\n\treverse_proxy localhost:8050\n}\n' "$1" | sudo tee /etc/caddy/Caddyfile >/dev/null
sudo systemctl enable -q caddy
sudo systemctl restart caddy show-dashboard
sudo systemctl disable -q --now show-web 2>/dev/null || true  # the random link isn't needed any more
EOS
  echo "DNS: $name points at this VM ($ip). HTTPS is ready within a minute."
  link
}

link() {
  local pw='cat ~/watcher/dashboard_password'  # GitHub Actions logs of a public repo are public: don't print it there
  [ -z "${CI:-}" ] || pw='echo "(hidden in CI logs)"'
  remote 'd=$(sudo head -1 /etc/caddy/Caddyfile 2>/dev/null | cut -d" " -f1)
          if systemctl is-active -q caddy && [ -n "$d" ]; then echo "Dashboard: https://$d"
          else echo "Dashboard: $(sudo journalctl -u show-web -o cat | grep -o "https://[a-z0-9-]*\.trycloudflare\.com" | tail -1)"; fi
          echo "Password:  $('"$pw"')   (username: anything)"'
}

stop() {
  [ "$(state)" = RUNNING ] || { echo "VM isn't running."; return 0; }
  gcloud compute instances stop "$VM" --zone "$ZONE"
  echo "stopped: nothing is lost, and only the disk and fixed IP bill (a few rupees a day). ./gcp.sh up starts it again."
}

github() {
  # One-time setup so the "vm" workflow (.github/workflows/vm.yml) can run this script from GitHub, e.g. from the
  # GitHub phone app. Keyless: GitHub proves to Google which repo and branch is asking (Workload Identity
  # Federation); only runs on this repo's main branch can act as the service account, which has rights in this project only.
  local project num repo sa pool=github provider=vm-buttons
  project=$(gcloud config get-value project 2>/dev/null)
  num=$(gcloud projects describe "$project" --format='value(projectNumber)')
  repo=$(git remote get-url origin | sed -E 's#^(git@github\.com:|https://github\.com/)##; s#\.git$##')
  sa=vm-buttons@$project.iam.gserviceaccount.com
  gcloud services enable iam.googleapis.com iamcredentials.googleapis.com sts.googleapis.com
  gcloud iam service-accounts describe "$sa" >/dev/null 2>&1 ||
    gcloud iam service-accounts create vm-buttons --display-name "GitHub Actions: VM buttons for $repo"
  for role in roles/compute.admin roles/iam.serviceAccountUser; do  # manage VMs, and run them as the default VM account
    for try in 1 2 3 4 5 6; do  # a new service account takes a few seconds to be usable
      gcloud projects add-iam-policy-binding "$project" --member "serviceAccount:$sa" --role "$role" --condition None --quiet >/dev/null && break
      [ $try = 6 ] && exit 1; sleep 10
    done
  done
  gcloud iam workload-identity-pools describe $pool --location global >/dev/null 2>&1 ||
    gcloud iam workload-identity-pools create $pool --location global --display-name "GitHub Actions"
  gcloud iam workload-identity-pools providers describe $provider --location global --workload-identity-pool $pool >/dev/null 2>&1 ||
    gcloud iam workload-identity-pools providers create-oidc $provider --location global --workload-identity-pool $pool \
      --issuer-uri https://token.actions.githubusercontent.com \
      --attribute-mapping google.subject=assertion.sub,attribute.repository=assertion.repository \
      --attribute-condition "assertion.repository == '$repo' && assertion.ref == 'refs/heads/main'"
  gcloud iam service-accounts add-iam-policy-binding "$sa" --role roles/iam.workloadIdentityUser --quiet >/dev/null \
    --member "principalSet://iam.googleapis.com/projects/$num/locations/global/workloadIdentityPools/$pool/attribute.repository/$repo"
  cat <<EOF

Done. On github.com/$repo: Settings > Secrets and variables > Actions.
Variables tab, New repository variable:
  GCP_PROJECT       $project
  GCP_SA            $sa
  GCP_WIF_PROVIDER  projects/$num/locations/global/workloadIdentityPools/$pool/providers/$provider
  VM_USER           $USER
  VM_TIMEZONE       $TZ_HERE
  DASHBOARD_DOMAIN  $(cat dashboard_domain 2>/dev/null || echo "(only if you use ./gcp.sh domain)")
Secrets tab, New repository secret:
  DASHBOARD_PASSWORD  your dashboard password
  CONFIG_JSON         the whole of config.json (only used when the button creates a brand-new VM)
  GH_SECRETS_TOKEN    lets "down" save the dashboard's settings into CONFIG_JSON. github.com > Settings >
                      Developer settings > Fine-grained tokens: only this repo, permission "Secrets: Read and write"
Then: Actions > vm > Run workflow.
EOF
}

save_config_secret() {  # $1 = config file. Keeps the dashboard's settings for the next VM the GitHub "up" button creates
  if [ -z "${GH_TOKEN:-}" ] && ! { command -v gh >/dev/null && gh auth status >/dev/null 2>&1; }; then
    [ -z "${CI:-}" ] || { echo "No GH_SECRETS_TOKEN secret, so the settings can't be saved. The VM is kept."; exit 1; }
    echo "(no gh CLI here, so the CONFIG_JSON GitHub secret wasn't updated. Your local config.json has everything)"; return 0
  fi
  # one line: GitHub hides each line of a secret in logs, so a multi-line one would blank out screen names
  python3 -c 'import json, sys; print(json.dumps(json.load(open(sys.argv[1])), separators=(",", ":")))' "$1" | gh secret set CONFIG_JSON ||
    { echo "Couldn't save the settings to the CONFIG_JSON secret, so the VM is kept."; exit 1; }
  echo "settings saved to the CONFIG_JSON GitHub secret: the next VM starts with them"
}

save() {
  [ "$(state)" = RUNNING ] || { echo "VM isn't running, so there's nothing to save."; exit 1; }
  gcloud compute scp "$AT:~/watcher/config.json" "config-$VM.json" --zone "$ZONE" >/dev/null
  save_config_secret "config-$VM.json"
  rm -f "config-$VM.json"
}

down() {
  local s; s=$(state)
  [ -n "$s" ] || { echo "No VM named $VM in $ZONE. Nothing to delete."; return 0; }
  if [ "$s" != RUNNING ] && [ -n "${CI:-}" ]; then
    echo "VM is $s, so its settings can't be saved. Press up first, then down. The VM is kept."; exit 1
  fi
  [ "$s" = RUNNING ] || echo "VM is $s, so its data can't be copied (./gcp.sh up first if you want it)."
  if [ "${1:-}" != "-y" ]; then
    read -rp "Delete VM $VM and its disk (watcher.db and the VM's config.json are copied here first; your config.json is backed up)? Type yes: " a
    [ "$a" = yes ] || { echo "Kept."; return 1; }
  fi
  if [ "$s" = RUNNING ]; then
    # if a copy fails, stop: the VM is kept so nothing is lost
    gcloud compute scp "$AT:~/watcher/watcher.db" "watcher-$VM.db" --zone "$ZONE" ||
      { echo "Couldn't copy watcher.db, so the VM is kept."; exit 1; }
    gcloud compute scp "$AT:~/watcher/config.json" "config-$VM.json" --zone "$ZONE" ||
      { echo "Couldn't copy config.json, so the VM is kept."; exit 1; }
    save_config_secret "config-$VM.json"
    # the dashboard edited the VM's config, so it becomes your local one (the old local one is kept as a backup)
    if [ -f config.json ]; then cp config.json config-before-down.json; fi
    mv "config-$VM.json" config.json
    echo "saved watcher-$VM.db; config.json now has the VM's tracking (your old one: config-before-down.json)"
  fi
  gcloud compute instances delete "$VM" --zone "$ZONE" --quiet
  local region=${ZONE%-*}  # the fixed IP from ./gcp.sh domain bills while kept, so let it go too
  if gcloud compute addresses describe "$VM-ip" --region "$region" >/dev/null 2>&1; then
    gcloud compute addresses delete "$VM-ip" --region "$region" --quiet
  fi
  echo "deleted. Nothing is billing any more."
}

case "${1:-}" in
  up) up ;;
  status) status ;;
  dashboard) dashboard ;;
  web) web ;;
  domain) domain "${2:-}" ;;
  link) link ;;
  stop) stop ;;
  save) save ;;
  github) github ;;
  logs) remote "sudo journalctl -u show-watcher -f -o cat" ;;
  ssh) gcloud compute ssh "$AT" --zone "$ZONE" ;;
  down) down "${2:-}" ;;
  *) sed -n '2,/^set /p' "$0" | sed -n 's/^# \{0,1\}//p'; exit 1 ;;
esac; exit  # on the same line, so bash never reads past here if this file is edited while it runs
