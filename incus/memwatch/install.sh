#!/bin/sh
# Install or update org's memory watcher on this node, as root, from a checkout of org-004/org:
#
#     sudo sh incus/memwatch/install.sh
#
# Installs /usr/local/lib/org-memwatch/memwatch.py, /etc/systemd/system/org-memwatch.service and,
# when it is not there yet, /etc/org-memwatch.json (an existing one is kept: it is the node's
# settings), makes /var/lib/org-memwatch, then enables and (re)starts org-memwatch.service.
# Run it again to update. To watch without killing, set "kill": false in /etc/org-memwatch.json
# and `systemctl restart org-memwatch`. To remove: `systemctl disable --now org-memwatch` and
# delete those files.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
if [ "$(id -u)" != 0 ]; then echo "install.sh: run as root (sudo sh $0)" >&2; exit 1; fi
command -v python3 >/dev/null || { echo "install.sh: python3 is needed" >&2; exit 1; }
command -v systemctl >/dev/null || { echo "install.sh: systemd is needed" >&2; exit 1; }
install -d -m 0755 /usr/local/lib/org-memwatch
install -m 0644 "$here/memwatch.py" /usr/local/lib/org-memwatch/memwatch.py
install -m 0644 "$here/org-memwatch.service" /etc/systemd/system/org-memwatch.service
install -d -m 0700 /var/lib/org-memwatch
if [ ! -e /etc/org-memwatch.json ]; then
  install -m 0644 "$here/org-memwatch.json" /etc/org-memwatch.json
fi
# The settings must parse before the service is restarted on them: one dry pass over this node's containers.
python3 -I /usr/local/lib/org-memwatch/memwatch.py --config /etc/org-memwatch.json --once --dry-run
systemctl daemon-reload
systemctl enable org-memwatch.service >/dev/null
systemctl restart org-memwatch.service
sleep 3
if ! systemctl is-active --quiet org-memwatch.service; then
  systemctl --no-pager status org-memwatch.service >&2 || true
  echo "install.sh: org-memwatch.service did not start" >&2
  exit 1
fi
echo "org-memwatch.service is running; its events: journalctl -u org-memwatch, /var/lib/org-memwatch/events.jsonl"
