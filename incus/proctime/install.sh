#!/bin/sh
# Install or update org's per-process records on this node, as root, from a checkout of org-004/org:
#
#     sudo sh incus/proctime/install.sh
#
# Installs bpftrace from the distribution when it is not there (apt), then
# /usr/local/lib/org-proctime/{proctime.py,proctime.bt}, /etc/systemd/system/org-proctime.service and,
# when it is not there yet, /etc/org-proctime.json (an existing one is kept: it is the node's settings),
# makes /var/lib/org-proctime, checks that the kernel answers (a few seconds of tracing that writes
# nothing), sets kernel.task_delayacct=1 (/etc/sysctl.d/90-org-proctime.conf), then enables and (re)starts
# org-proctime.service. Run it again to update. To remove:
# `systemctl disable --now org-proctime` and delete those files; the records are in
# /var/lib/org-proctime/records.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
if [ "$(id -u)" != 0 ]; then echo "install.sh: run as root (sudo sh $0)" >&2; exit 1; fi
command -v python3 >/dev/null || { echo "install.sh: python3 is needed" >&2; exit 1; }
command -v systemctl >/dev/null || { echo "install.sh: systemd is needed" >&2; exit 1; }
[ -e /sys/kernel/btf/vmlinux ] || { echo "install.sh: this kernel has no BTF (/sys/kernel/btf/vmlinux)" >&2; exit 1; }
if ! command -v bpftrace >/dev/null; then
  command -v apt-get >/dev/null || { echo "install.sh: bpftrace is needed, and there is no apt-get to install it with" >&2; exit 1; }
  DEBIAN_FRONTEND=noninteractive apt-get install -y -q --no-install-recommends bpftrace >/dev/null \
    || { apt-get update -q >/dev/null && DEBIAN_FRONTEND=noninteractive apt-get install -y -q --no-install-recommends bpftrace >/dev/null; }
fi
install -d -m 0755 /usr/local/lib/org-proctime
install -m 0644 "$here/proctime.py" /usr/local/lib/org-proctime/proctime.py
install -m 0644 "$here/proctime.bt" /usr/local/lib/org-proctime/proctime.bt
install -m 0644 "$here/org-proctime.service" /etc/systemd/system/org-proctime.service
install -d -m 0700 /var/lib/org-proctime
if [ ! -e /etc/org-proctime.json ]; then
  install -m 0644 "$here/org-proctime.json" /etc/org-proctime.json
fi
# The kernel's delay accounting (how long a task waited on disk, swap-in, reclaim, thrashing, compaction):
# off by default in Debian's kernel; the records carry it as `delay`. Undo: delete the file, sysctl 0.
printf 'kernel.task_delayacct = 1\n' > /etc/sysctl.d/90-org-proctime.conf
sysctl -q -w kernel.task_delayacct=1
systemctl daemon-reload
# The settings must parse and the kernel must answer before the service is (re)started on them. A running
# service is stopped first: two tracers would both count, and the check is one.
systemctl stop org-proctime.service 2>/dev/null || true
python3 -I /usr/local/lib/org-proctime/proctime.py --config /etc/org-proctime.json --check >/dev/null
systemctl enable org-proctime.service >/dev/null
systemctl restart org-proctime.service
sleep 5
if ! systemctl is-active --quiet org-proctime.service; then
  systemctl --no-pager status org-proctime.service >&2 || true
  echo "install.sh: org-proctime.service did not start" >&2
  exit 1
fi
echo "org-proctime.service is running; its records: /var/lib/org-proctime/records, its journal: journalctl -u org-proctime"
