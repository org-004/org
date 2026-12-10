#!/bin/sh
# Install or update, as the org user on org-main, the hourly collection of every node's per-process
# records (collect.py beside this file, run from the installed release so that it follows `org upgrade`):
#
#     sh incus/proctime/install-collect.sh
#
# Writes ~/.config/systemd/user/org-proctime-collect.{service,timer} and enables the timer: every hour
# it pulls each node's records into ~/.org/proctime (kept 30 days), writes a summary into each finished
# run's ledger folder (~/.org/runs/<run>/proctime.json), and rewrites the desk's proctime/ranking.md.
# To remove: `systemctl --user disable --now org-proctime-collect.timer` and delete the two files.
set -eu
[ "$(id -u)" != 0 ] || { echo "install-collect.sh: run it as the org user, not as root" >&2; exit 1; }
release="$HOME/.local/share/org/current"
[ -f "$release/incus/proctime/collect.py" ] || { echo "install-collect.sh: $release has no incus/proctime/collect.py: upgrade org first" >&2; exit 1; }
units="$HOME/.config/systemd/user"
mkdir -p "$units"
cat > "$units/org-proctime-collect.service" <<UNIT
# Written by incus/proctime/install-collect.sh of org-004/org.
[Unit]
Description=org: bring every node's per-process records home and sum them up

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 -I %h/.local/share/org/current/incus/proctime/collect.py --into %h/.org/proctime --runs %h/.org/runs --ranking %h/.org/desk/proctime/ranking.md --local-name ${ORG_NODE_NAME:-vm}
Nice=10
TimeoutStartSec=1800
UNIT
cat > "$units/org-proctime-collect.timer" <<UNIT
# Written by incus/proctime/install-collect.sh of org-004/org.
[Unit]
Description=org: collect every node's per-process records, hourly

[Timer]
OnCalendar=hourly
RandomizedDelaySec=120
Persistent=true

[Install]
WantedBy=timers.target
UNIT
systemctl --user daemon-reload
systemctl --user enable --now org-proctime-collect.timer >/dev/null
systemctl --user start org-proctime-collect.service
echo "org-proctime-collect.timer is on; last run: $(journalctl --user -u org-proctime-collect -n 1 -o cat 2>/dev/null)"
