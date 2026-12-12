"""Run with a stopped Incus template and a local bazel-test-budgets checkout.

    python3 tests/live_bazel_incus.py org-base ../bazel-test-budgets

Needs a Debian 13 system container with nesting, Bazel 9.3.0 or Bazelisk, a
C++ toolchain, Python 3 and tmux. Only a disposable copy runs. No tokens.
"""
from pathlib import Path
import subprocess
import sys
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from org.dispatch import start_script
from org.transport import Incus

OBSERVER = "fbae412adff053da5dd2547f05adcc38f36cc7dc"

# Stand in for the engineer at the entrypoint reached by start_script.
JOB = r"""
import os
os.execl("/bin/bash", "bash", "-ec", '''
exec > "$HOME/probe.log" 2>&1
trap 'echo $? > "$HOME/probe.status"' EXIT
cd "$HOME/budget-probe"
test "$(cat /sys/fs/cgroup/memory.max)" = 3221225472
cat /proc/self/cgroup
server=$(bazel info server_pid)
test "$(cat /proc/$server/cgroup)" = "$(cat /proc/self/cgroup)"
bazel test --run_under=//:observer //:baseline
if bazel test --run_under=//:observer //:memory_over //:cpu_over; then exit 1; fi
test "$server" = "$(bazel info server_pid)"
echo "Reused Bazel server $server"
''')
"""


def probe(tr, mode):
    tr.run('rm -f probe.status probe.log; mkdir -p org-runs/probe/.org/org; '
           'cat > org-runs/probe/.org/org/__main__.py', input=JOB.encode())
    started = tr.run(start_script("probe", mode), build_session=True).stdout.decode().strip()
    if started != mode:
        raise RuntimeError(f"expected {mode}, got {started}")
    result = tr.run('for i in $(seq 1 180); do test -s probe.status && break; sleep 1; done; '
                    'cat probe.log; test "$(cat probe.status)" = 0', timeout=195, check=False)
    log = result.stdout.decode()
    if result.returncode or '"outcome":"PASS"' not in log or '"outcome":"MEMORY"' not in log or '"outcome":"CPU"' not in log:
        raise RuntimeError(log + result.stderr.decode())
    print(mode, *[line for line in log.splitlines() if line.startswith(("0::", "Reused", "BUDGET "))], sep="\n")


def main(base, checkout):
    archive = subprocess.check_output(["git", "-C", checkout, "archive", OBSERVER])
    name = "org-budget-" + uuid.uuid4().hex[:12]
    tr = Incus.create(base, name, {"limits.memory": "3GiB"})
    try:
        tr.run("mkdir budget-probe && tar xf - -C budget-probe", input=archive)
        probe(tr, "tmux")
        Incus.stop(name)
        probe(Incus.start(name), "nohup")
    finally:
        Incus.delete(name)


if __name__ == "__main__":
    main(*sys.argv[1:])
