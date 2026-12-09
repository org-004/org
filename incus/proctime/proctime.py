#!/usr/bin/env python3
"""proctime: on one node, as root, write one record for every process that ends in one of org's
containers or among org's own processes on the node: what it was, how long it lived, the CPU it used,
how long it waited for a core and what else held it.

An engineer's hours go to commands nobody sees whole: the events of a run name the command the
session started, not what that command started, and a sampler misses whatever lives less than its
interval (a test suite is thousands of processes of a few milliseconds). The kernel knows each one
exactly. This service starts `proctime.bt` under bpftrace (eBPF: an exec, a fork, a thread's exit and
the freeing of a dead task) and folds its lines into one record a process, written when the process
is gone.

It keeps no opinion: every process of every container whose name starts with `prefix`, and of the
node's user slices named in `host_slices` (org's own services and the manager's sessions), is written
whole, nothing is grouped, named or dropped. What to make of the records is decided by whoever reads
them. Checked against the container's own cgroup on Linux 6.12 arm64 (2026-12-09, a container made
under the tracer, 16,299 processes in 8 minutes): the records' CPU plus what was still alive came to
99.8 % of `cpu.stat`, no event lost.

A record is one JSON line in `<state_dir>/records/<container>.jsonl`, or for a host slice
`host-<slice>-<YYYYMMDD>.jsonl` (`host-user-2000-20261209.jsonl`: one file a day, by the record's date):

    v           2
    kind        "exit": the process is gone (every field below); "alive": a process that has lived
                `alive_every_s` or more, written every `alive_every_s` while it lives (below)
    end         when its last thread exited, seconds since the epoch
    elapsed_ns  from the process's start to that moment
    cpu_ns      CPU of all its threads (user and system), final: read when the kernel frees each one
    wait_ns     how long its threads were runnable and waited for a core
    threads     how many threads it had over its life
    pid, ppid   as the node numbers them (not the container's own numbers); ppid at its exit
    comm        the kernel's name of the thread that exited last
    argv        the command line of its last exec, each argument cut at `max_arg_chars`, at most
                `max_args` of them, secrets replaced (below); null when none is known
    argv_from   "proc" (read from /proc at the exec), "bpf" (the process was gone by then: the first
                six arguments as the kernel saw them), "fork" (it never exec'd: its parent's), "scan"
                (it was alive when this service started), "none"
    exit        its exit code, or null when a signal ended it
    signal      the signal that ended it, or null
    pre         true when it was alive before this service started (then `argv_from` is "scan")
    unfreed     true when the kernel had not freed every thread `free_wait_s` after the exit (a
                zombie nobody reaped): `cpu_ns` and `wait_ns` are then as of the exit, a little short
    delay_dropped  true when a thread's delay was longer than its process had lived and was left out
                (a wait under way when accounting was switched on reads as the whole uptime)
    delay       what else held its threads, in ns, from the kernel's delay accounting (on while
                `kernel.task_delayacct` is 1; install.sh sets it): `blkio` waiting for disk, `swapin`,
                `reclaim` (direct memory reclaim), `thrashing` (refaulting its own evicted pages),
                `compact`; only those above zero, absent when all are. What is left of `elapsed_ns`
                after CPU, the wait for a core and these is sleeping: on a child, a lock, the network,
                a pipe or a timer, which the record does not tell apart.

An "alive" record (`v`, `kind`, `at`, `start`, `pid`, `ppid`, `comm`, `argv`, `cpu_ns`, `wait_ns`,
`threads`) adds the threads alive at `at` (their /proc schedstat) to the threads of the process that
have exited since this service started (from the kernel's lines), so the difference between two alive
records of one process is exactly what it used between them; `threads` counts the threads alive. A
long-lived process (a build server, an agent's session, a service) is otherwise seen only when it ends.

Lines are in the order processes ended. A process still alive when its container is removed is killed
by the removal and so has a record; one alive when this service stops has none.

Secrets: a command line can carry a token. Before a record is written, each argument has GitHub and
Anthropic tokens, `Bearer`/`token` credentials, `user:password@` in a URL and the value of any
`...token=`, `...secret=`, `...password=`, `...key=` replaced by `***`. The records are root's on the
node and are still not to be published as they are.

Where the records go: the node's own disk, and, every `push_every_s`, a copy of each file that grew
into the instance `dropbox` of the same Incus project (org's build cache container, which every node
has) under `/var/lib/org-proctime/`, through the local Incus socket (`incus file push`). That is how
`org-main`, which reaches a remote node's Incus for that project and nothing else of the node, reads
a remote node's records: `incus file pull -r <remote>:<dropbox>/var/lib/org-proctime <dir>`. A file
not written for `keep_days` is deleted in both places.

What it does as root, and nothing more: runs bpftrace with `proctime.bt` (tracepoints; it reads kernel
memory and changes nothing), reads `/proc/<pid>/` (cmdline, stat, cgroup, the threads' schedstat), writes under `<state_dir>`, and pushes and
deletes files under `/var/lib/org-proctime/` of the one instance `dropbox`. It never enters an
engineer's container and never signals a process.

Known limits: reading `/proc/<pid>/cmdline` can wait on a process whose container thrashes at its
memory limit, and events can then be lost (counted in the `stats` line; the memory watcher ends such
an episode). Memory by process is not recorded: the kernel's peak at exit includes the parent's image
before the exec.

Configuration: `/etc/org-proctime.json` (or `--config`), every key optional:

    project        "user-2000"  the Incus project of org's containers
    prefix         "org-"       containers whose records are kept, by the start of the instance name
    state_dir      "/var/lib/org-proctime"
    keep_days      14
    max_args       24
    max_arg_chars  300
    free_wait_s    10
    dropbox        "org-cache"  "" keeps the records on the node only
    push_every_s   300
    host_slices    ["user-2000.slice"]  the node's user slices whose processes are kept (org's user)
    alive_every_s  600

`python3 proctime.py [--config FILE] [--check]`; `--check` attaches for a few seconds, writes nothing,
and exits 0 when the kernel answered. One JSON line on stdout (the journal) every five minutes says
how many records were written and how many events were lost. Standard library only, Python 3.7 or
later; needs bpftrace 0.20 or later and a kernel with BTF. Install: `incus/proctime/install.sh`.
"""
from __future__ import annotations

import json
import os
import re
import selectors
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

DEFAULTS = {
    "project": "user-2000",
    "prefix": "org-",
    "state_dir": "/var/lib/org-proctime",
    "keep_days": 14,
    "max_args": 24,
    "max_arg_chars": 300,
    "free_wait_s": 10,
    "dropbox": "org-cache",
    "push_every_s": 300,
    "host_slices": ["user-2000.slice"],
    "alive_every_s": 600,
    "bpftrace": ["bpftrace"],
    "incus": ["incus"],
}
NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")  # an Incus instance name: no `_`, no `/`, no `.`
PROJECT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")
BOX_DIR = "/var/lib/org-proctime"  # in the dropbox instance
STRLEN = 200            # BPFTRACE_MAX_STRLEN: the cut of each of the six in-kernel arguments
CMDLINE_BYTES = 65536
DYING_KEEP_S = 600      # a thread exited and never freed (a zombie) is forgotten after this
STATS_EVERY_S = 300
INCUS_TIMEOUT_S = 120
SLICE_RE = re.compile(r"user-[0-9]{1,10}\.slice")
DELAYS = ("blkio", "swapin", "reclaim", "thrashing", "compact")  # the order of proctime.bt's R line

# What is replaced in an argument: (pattern, replacement). Order matters: the specific shapes first.
SECRETS: List[Tuple["re.Pattern[str]", str]] = [
    (re.compile(r"github_pat_[A-Za-z0-9_]{20,}"), "***"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"), "***"),
    (re.compile(r"\bsk-ant-[A-Za-z0-9_-]{8,}"), "***"),
    (re.compile(r"(://[^/@:\s]*):[^/@\s]+@"), r"\1:***@"),
    (re.compile(r"(?i)\b(bearer|token)(\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1\2***"),
    (re.compile(r"(?i)([A-Za-z0-9_-]*(?:token|secret|passw(?:or)?d|apikey|[A-Za-z0-9][-_]key)\s*[=:]\s*)(?!\*\*\*)(\"[^\"]*\"|'[^']*'|[^\s\"'&;]+)"),
     r"\1***"),
]


# ---------------------------------------------------------------- pure parts

def redact(text: str) -> str:
    for pattern, put in SECRETS:
        text = pattern.sub(put, text)
    return text


def clean(argv: List[str], max_args: int, max_chars: int) -> List[str]:
    """The command line as it is written: secrets replaced, each argument and the count cut."""
    out = []
    for a in argv[:max_args]:
        a = redact(a)
        out.append(a if len(a) <= max_chars else a[:max_chars] + "…")
    if len(argv) > max_args:
        out.append("…+%d" % (len(argv) - max_args))
    return out


def container_of(top: str, project: str, prefix: str) -> Optional[str]:
    """The instance name from a top-level cgroup's name, when it is one of ours."""
    head = "lxc.payload.%s_" % project
    if not top.startswith(head):
        return None
    name = top[len(head):]
    return name if name.startswith(prefix) and NAME_RE.fullmatch(name) else None


def group_of(top: str, second: str, cfg: dict) -> Optional[str]:
    """Where a process's record goes, from its first two cgroup levels: an instance's name, `host-<slice>`
    for a kept user slice of the node, or None (not ours)."""
    name = container_of(top, cfg["project"], cfg["prefix"])
    if name is not None:
        return name
    if top == "user.slice" and second in cfg["host_slices"]:
        return "host-" + second[:-len(".slice")]
    return None


def file_of(group: str, end: float) -> str:
    """A container's records are one file; a host slice's, one a day (it never ends)."""
    if group.startswith("host-"):
        return "%s-%s" % (group, time.strftime("%Y%m%d", time.localtime(end)))
    return group


def read_cmdline(proc: Path, pid: int) -> Optional[List[str]]:
    try:
        with open(str(proc / str(pid) / "cmdline"), "rb") as f:
            raw = f.read(CMDLINE_BYTES)
    except OSError:
        return None
    argv = [a for a in raw.decode("utf-8", "replace").split("\0")]
    while argv and argv[-1] == "":
        argv.pop()
    return argv or None


class Tracker:
    """Folds proctime.bt's lines into records. No clock and no file of its own: `feed` is given the
    fields of a line and the time, and returns the records that line finished."""

    def __init__(self, cfg: dict, proc: Path = Path("/proc"), epoch_of: Optional[Callable[[int], float]] = None):
        self.cfg, self.proc = cfg, proc
        self.epoch_of = epoch_of or (lambda ns: ns / 1e9)
        self.cmd: Dict[int, dict] = {}          # pid (or a thread's tid, as its process's) -> {"argv", "from", "pre"}
        self.asked: Dict[int, List[str]] = {}   # pid -> the arguments of its last execve call
        self.live: Dict[int, dict] = {}         # pid -> the sums of its threads that have exited, until it is written
        self.dying: Dict[int, tuple] = {}       # task address -> (its process's sums, cpu and wait at the exit, when)
        self.waiting: Dict[int, dict] = {}      # id -> a process whose leader exited and whose frees are awaited
        self.attached = False
        self.counts = {"records": 0, "unfreed": 0, "ours": 0, "delay_dropped": 0}

    def scan(self) -> None:
        """Every process alive now: its command line, marked as older than this service."""
        try:
            names = os.listdir(str(self.proc))
        except OSError:
            return
        for n in names:
            if n.isdigit():
                argv = read_cmdline(self.proc, int(n))
                if argv:
                    self.cmd[int(n)] = {"argv": argv, "from": "scan", "pre": True}

    def feed(self, f: List[str], now: float) -> List[dict]:
        kind = f[0]
        try:
            if kind == "T" and len(f) >= 14:
                return self._exit(f, now)
            if kind == "R" and len(f) == 4 + len(DELAYS):
                return self._free(int(f[1]), int(f[2]), int(f[3]), [int(x) for x in f[4:]])
            if kind == "F" and len(f) == 3:
                parent = self.cmd.get(int(f[1]))
                if parent is not None:
                    self.cmd[int(f[2])] = {"argv": parent["argv"], "from": parent["from"] if parent["from"] == "none" else "fork"}
            elif kind == "X" and len(f) >= 4:
                pid = int(f[1])
                argv, how = read_cmdline(self.proc, pid), "proc"
                if argv is None:
                    argv, how = self.asked.get(pid), "bpf"
                self.asked.pop(pid, None)
                self.cmd[pid] = {"argv": argv, "from": how} if argv else {"argv": None, "from": "none"}
            elif kind == "E" and len(f) >= 3:
                self.asked[int(f[1])] = [a for a in f[2:] if a]
            elif kind == "B":
                self.attached = True
                self.scan()
        except ValueError:
            pass  # a line cut or mangled: one event is lost, not the service
        return []

    def _exit(self, f: List[str], now: float) -> List[dict]:
        # The process ends with its leader (tid == pid): the kernel frees the leader only once every other
        # thread is gone and the process is reaped, so the record is written at the leader's free. The
        # line's `live` (threads left) is not used: threads that exit together (an exit_group) can all read
        # 0, which split one process into two records (seen 12-09: 9 of ~5,000, among them the heaviest).
        t, pid, tid, ppid, cpu, wait, _live, status, start, task = (int(x) for x in f[1:11])
        top, second, comm = f[11], f[12], "\t".join(f[13:])
        st = self.live.get(pid)
        if st is None:
            st = self.live[pid] = {"pid": pid, "cpu": 0, "wait": 0, "threads": 0, "open": 0, "rec": None, "done": False,
                                   "leader": None, "leader_freed": False, "delay": [0] * len(DELAYS)}
        st["cpu"] += cpu; st["wait"] += wait; st["threads"] += 1; st["open"] += 1
        self.dying[task] = (st, cpu, wait, now, max(0, t - start))
        if st["done"]:
            st["at"] = now
        if tid != pid:
            self.cmd.pop(tid, None)
            return []
        info = self.cmd.pop(pid, None)
        self.asked.pop(pid, None)
        st["done"], st["at"], st["leader"] = True, now, task
        name = group_of(top, second, self.cfg)
        if name is not None:
            argv = info["argv"] if info else None
            sig = status & 0x7F
            end = round(self.epoch_of(t), 3)
            name = file_of(name, end)
            rec = {"v": 2, "kind": "exit", "end": end, "elapsed_ns": max(0, t - start), "cpu_ns": 0, "wait_ns": 0,
                   "threads": 0, "pid": pid, "ppid": ppid, "comm": comm,
                   "argv": clean(argv, self.cfg["max_args"], self.cfg["max_arg_chars"]) if argv else None,
                   "argv_from": (info["from"] if argv else "none") if info else "none",
                   "exit": None if sig else (status >> 8) & 0xFF, "signal": sig or None}
            if info and info.get("pre"):
                rec["pre"] = True
            st["rec"] = (name, rec)
        self.waiting[id(st)] = st
        return []

    def _free(self, task: int, cpu: int, wait: int, delay: Optional[List[int]] = None) -> List[dict]:
        d = self.dying.pop(task, None)
        if d is None:
            return []
        st, cpu0, wait0, _, lived = d
        st["cpu"] += cpu - cpu0; st["wait"] += wait - wait0; st["open"] -= 1
        for i, v in enumerate(delay or []):
            # A thread cannot have waited longer than its process had lived when it exited. More is a delay
            # that began before accounting was switched on (its start reads 0, so it spans the uptime).
            if v > lived:
                self.counts["delay_dropped"] += 1
                st["delay_dropped"] = True
            else:
                st["delay"][i] += v
        if task == st["leader"]:
            st["leader_freed"] = True
        if st["leader_freed"] and st["open"] == 0 and id(st) in self.waiting:
            return self._finish(st, False)
        return []

    def _finish(self, st: dict, unfreed: bool) -> List[dict]:
        self.waiting.pop(id(st), None)
        if self.live.get(st["pid"]) is st:
            del self.live[st["pid"]]
        self.counts["records"] += 1
        if st["rec"] is None:
            return []
        name, rec = st["rec"]
        rec.update(cpu_ns=st["cpu"], wait_ns=st["wait"], threads=st["threads"])
        held = {k: v for k, v in zip(DELAYS, st["delay"]) if v > 0}
        if held:
            rec["delay"] = held
        if st.get("delay_dropped"):
            rec["delay_dropped"] = True
        if unfreed:
            rec["unfreed"] = True
            self.counts["unfreed"] += 1
        self.counts["ours"] += 1
        return [{"container": name, "record": rec}]

    def flush(self, now: float, everything: bool = False) -> List[dict]:
        """Records whose frees did not come in time, and the forgetting of threads never freed."""
        out: List[dict] = []
        for st in [s for s in self.waiting.values() if everything or now - s["at"] >= self.cfg["free_wait_s"]]:
            out += self._finish(st, True)
        for task in [k for k, d in self.dying.items() if now - d[3] >= DYING_KEEP_S]:
            del self.dying[task]
        return out


def alive(cfg: dict, proc: Path, now: float, boot: float, hz: int, exited: Optional[Dict[int, dict]] = None) -> List[dict]:
    """An "alive" record for every kept process that has lived `alive_every_s` or more; `exited` is the
    Tracker's `live` (pid -> the sums of its threads that have exited)."""
    out: List[dict] = []
    try:
        names = [n for n in os.listdir(str(proc)) if n.isdigit()]
    except OSError:
        return out
    for n in names:
        d = proc / n
        try:
            cg = (d / "cgroup").read_text()
            stat = (d / "stat").read_text()
        except OSError:
            continue
        path = next((line[3:].strip() for line in cg.splitlines() if line.startswith("0::")), "")
        parts = path.strip("/").split("/")
        group = group_of(parts[0], parts[1] if len(parts) > 1 else "", cfg)
        if group is None:
            continue
        comm = stat[stat.find("(") + 1:stat.rfind(")")]
        rest = stat[stat.rfind(")") + 2:].split()
        try:
            ppid, start = int(rest[1]), boot + int(rest[19]) / hz
        except (IndexError, ValueError):
            continue
        if now - start < cfg["alive_every_s"]:
            continue
        cpu = wait = threads = 0
        try:
            for t in os.listdir(str(d / "task")):
                try:
                    f = (d / "task" / t / "schedstat").read_text().split()
                    cpu += int(f[0]); wait += int(f[1]); threads += 1
                except (OSError, ValueError, IndexError):
                    pass
        except OSError:
            continue
        gone = (exited or {}).get(int(n))
        if gone is not None:
            cpu += gone["cpu"]; wait += gone["wait"]
        argv = read_cmdline(proc, int(n))
        out.append({"container": file_of(group, now), "record": {
            "v": 2, "kind": "alive", "at": round(now, 3), "start": round(start, 3), "pid": int(n), "ppid": ppid,
            "comm": comm, "argv": clean(argv, cfg["max_args"], cfg["max_arg_chars"]) if argv else None,
            "cpu_ns": cpu, "wait_ns": wait, "threads": threads}})
    return out


def boot_time(proc: Path) -> float:
    for line in (proc / "stat").read_text().splitlines():
        if line.startswith("btime "):
            return float(line.split()[1])
    raise ValueError("no btime in %s/stat" % proc)


# ---------------------------------------------------------------- files and the dropbox

class Records:
    """One file a container, appended; which of them grew since they were last copied."""

    def __init__(self, directory: Path):
        self.dir = directory
        self.files: Dict[str, object] = {}
        self.grew: set = set()
        self.lock = threading.Lock()

    def write(self, items: List[dict]) -> None:
        for it in items:
            f = self.files.get(it["container"])
            if f is None:
                f = self.files[it["container"]] = open(str(self.dir / (it["container"] + ".jsonl")), "a", encoding="utf-8")
            f.write(json.dumps(it["record"], ensure_ascii=False, separators=(",", ":")) + "\n")
            with self.lock:
                self.grew.add(it["container"])

    def settle(self) -> None:
        for f in self.files.values():
            f.flush()
        if len(self.files) > 64:  # containers long gone: their files are reopened if they ever write again
            self.close()

    def close(self) -> None:
        for f in self.files.values():
            f.close()
        self.files = {}

    def take_grown(self) -> List[str]:
        with self.lock:
            names, self.grew = sorted(self.grew), set()
        return names


class Dropbox:
    """Copies grown files into the dropbox instance and deletes old ones, in a thread of its own so
    that a slow Incus never keeps the kernel's lines waiting."""

    def __init__(self, cfg: dict, records: Records, say: Callable[[dict], None]):
        self.cfg, self.records, self.say = cfg, records, say
        self.failed: Optional[str] = None

    def incus(self, args: List[str]) -> Optional[str]:
        try:
            p = subprocess.run(list(self.cfg["incus"]) + args + ["--project", self.cfg["project"]], stdin=subprocess.DEVNULL,
                               capture_output=True, timeout=INCUS_TIMEOUT_S)
        except (OSError, subprocess.TimeoutExpired) as e:
            return str(e)[:200]
        return None if p.returncode == 0 else p.stderr.decode("utf-8", "replace").strip()[-200:]

    def push(self) -> None:
        box = self.cfg["dropbox"]
        again = []
        for name in self.records.take_grown():
            path = self.records.dir / (name + ".jsonl")
            err = self.incus(["file", "push", "-p", "--mode", "0644", str(path), "%s%s/%s.jsonl" % (box, BOX_DIR, name)]) if box else None
            if err is not None:
                again.append(name)
                if err != self.failed:  # said once a cause, not once a file a round
                    self.failed = err
                    self.say({"event": "push-failed", "dropbox": box, "error": err})
        with self.records.lock:
            self.records.grew.update(again)
        if not again:
            self.failed = None

    def sweep(self, now: float) -> None:
        limit = now - 86400.0 * float(self.cfg["keep_days"])
        try:
            paths = list(self.records.dir.glob("*.jsonl"))
        except OSError:
            return
        for path in paths:
            try:
                if path.stat().st_mtime >= limit:
                    continue
                path.unlink()
            except OSError:
                continue
            if self.cfg["dropbox"]:
                self.incus(["file", "delete", "%s%s/%s" % (self.cfg["dropbox"], BOX_DIR, path.name)])

    def loop(self, stop: threading.Event) -> None:
        last_sweep = 0.0
        while not stop.wait(float(self.cfg["push_every_s"])):
            self.push()
            if time.time() - last_sweep >= 3600:
                last_sweep = time.time()
                self.sweep(last_sweep)
        self.push()


# ---------------------------------------------------------------- the service

def load_config(path: Optional[str]) -> dict:
    cfg = dict(DEFAULTS)
    if path:
        with open(path, encoding="utf-8") as f:
            given = json.load(f)
        if not isinstance(given, dict):
            raise ValueError("%s: not a JSON object" % path)
        unknown = sorted(set(given) - set(DEFAULTS))
        if unknown:
            raise ValueError("%s: unknown key(s): %s" % (path, ", ".join(unknown)))
        cfg.update(given)
    if not PROJECT_RE.fullmatch(str(cfg["project"])):
        raise ValueError("project %r is not an Incus project name" % (cfg["project"],))
    if cfg["dropbox"] and not NAME_RE.fullmatch(str(cfg["dropbox"])):
        raise ValueError("dropbox %r is not an Incus instance name" % (cfg["dropbox"],))
    if not isinstance(cfg["host_slices"], list) or not all(isinstance(x, str) and SLICE_RE.fullmatch(x) for x in cfg["host_slices"]):
        raise ValueError("host_slices must be a list of names like \"user-2000.slice\"")
    for key in ("keep_days", "max_args", "max_arg_chars", "free_wait_s", "push_every_s", "alive_every_s"):
        if not isinstance(cfg[key], (int, float)) or isinstance(cfg[key], bool) or cfg[key] <= 0:
            raise ValueError("%s must be a positive number" % key)
    cfg["max_args"], cfg["max_arg_chars"] = int(cfg["max_args"]), int(cfg["max_arg_chars"])
    return cfg


def lines_of(fd: int, sel: selectors.BaseSelector, buf: bytearray, timeout: float) -> Optional[List[bytes]]:
    """Whole lines read from fd within `timeout`; [] when none came, None at end of file."""
    if not sel.select(timeout):
        return []
    chunk = os.read(fd, 1 << 20)
    if not chunk:
        return None
    buf += chunk
    *whole, rest = bytes(buf).split(b"\n")
    buf[:] = rest
    return whole


def main(argv: List[str]) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="org's per-process records on one node")
    ap.add_argument("--config")
    ap.add_argument("--check", action="store_true", help="attach for a few seconds, write nothing")
    a = ap.parse_args(argv)
    try:
        cfg = load_config(a.config)
    except (OSError, ValueError) as e:
        print("proctime: %s" % e, file=sys.stderr)
        return 2

    def say(event: dict) -> None:
        print(json.dumps(dict({"at": round(time.time(), 1)}, **event), sort_keys=True), flush=True)

    here = Path(__file__).resolve().parent
    bt = subprocess.Popen(list(cfg["bpftrace"]) + ["-q", "-f", "json", str(here / "proctime.bt")], stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=dict(os.environ, BPFTRACE_MAX_STRLEN=str(STRLEN)))
    stopping = threading.Event()
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda *_: (stopping.set(), bt.send_signal(signal.SIGINT)))
    offset = lambda: time.time() - time.clock_gettime(time.CLOCK_MONOTONIC)  # noqa: E731  bpftrace's nsecs are CLOCK_MONOTONIC
    tracker = Tracker(cfg, epoch_of=lambda ns: ns / 1e9 + offset())
    records: Optional[Records] = None
    box_thread = None
    if not a.check:
        directory = Path(cfg["state_dir"]) / "records"
        directory.mkdir(parents=True, exist_ok=True)
        os.chmod(str(Path(cfg["state_dir"])), 0o700)
        records = Records(directory)
        box = Dropbox(cfg, records, say)
        box_thread = threading.Thread(target=box.loop, args=(stopping,), daemon=True)
        box_thread.start()
    sel = selectors.DefaultSelector()
    fd = bt.stdout.fileno()
    sel.register(fd, selectors.EVENT_READ)
    buf = bytearray()
    lost, started, last_stats, last_flush = 0, time.time(), time.time(), time.time()
    last_alive, boot, hz = time.time(), boot_time(Path("/proc")), os.sysconf("SC_CLK_TCK")
    while True:
        got = lines_of(fd, sel, buf, 1.0)
        now = time.time()
        if got is None:
            break
        out: List[dict] = []
        for raw in got:
            try:
                ev = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                continue
            if ev.get("type") == "lost_events":
                lost += int((ev.get("data") or {}).get("events", 0))
            elif ev.get("type") == "printf":
                out += tracker.feed(str(ev.get("data", "")).rstrip("\n").split("\t"), now)
        if now - last_flush >= 1.0:
            last_flush = now
            out += tracker.flush(now)
        if records is not None and now - last_alive >= cfg["alive_every_s"]:
            last_alive = now
            out += alive(cfg, Path("/proc"), now, boot, hz, tracker.live)
        if records is not None and out:
            records.write(out)
        if records is not None:
            records.settle()
        if a.check and (tracker.attached and now - started >= 3 or now - started >= 60):
            bt.send_signal(signal.SIGINT)
            a.check = False  # asked once; the loop ends at end of file
            stopping.set()
        if now - last_stats >= STATS_EVERY_S:
            last_stats = now
            say({"event": "stats", "lost": lost, "tracked": len(tracker.cmd), "dying": len(tracker.dying), **tracker.counts})
    err = bt.stderr.read().decode("utf-8", "replace").strip()
    code = bt.wait()
    if records is not None:
        records.write(tracker.flush(time.time(), everything=True))
        records.close()
    stopping.set()
    if box_thread is not None:
        box_thread.join(INCUS_TIMEOUT_S)
    say({"event": "stopped", "bpftrace": code, "attached": tracker.attached, "lost": lost, **tracker.counts})
    if not tracker.attached:
        print("proctime: bpftrace did not attach (exit %s): %s" % (code, err[-1500:]), file=sys.stderr)
        return 1
    return 0 if stopping.is_set() and code in (0, -2, -15, 130) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
