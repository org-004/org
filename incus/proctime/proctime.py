#!/usr/bin/env python3
"""proctime: on one node, as root, write one record for every process that ends in one of org's
containers or among org's own processes on the node: what it was, how long it lived, the CPU it used,
how long it waited for a core and what else held it.

An engineer's hours go to commands nobody sees whole: the events of a run name the command the
session started, not what that command started, and a sampler misses whatever lives less than its
interval (a test suite is thousands of processes of a few milliseconds). The kernel knows each one
exactly. This service starts `proctime.bt` under bpftrace (eBPF: an exec, a fork, a thread's exit, the last use of a memory image before it is torn down, an
OOM-killer choice and the freeing of a dead task) and folds its lines into one record a process, written when the process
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
    peak_rss_kb the process's own peak resident memory in KiB (file, anonymous and shared pages mapped
                into it), the `VmHWM` of /proc/<pid>/status as it stood when the process gave up its
                memory image: the image made by its last exec, so a small child of a large parent
                reads its own size, not the parent's (the kernel's `getrusage` figure carries the
                parent's image through fork and exec and is not used). The largest over its threads.
                Absent when not known: no memory image (a kernel thread, a zombie's second record), an
                image shared with its parent (a `vfork` child before its exec), or a record written
                before this field existed. Pages are counted as the kernel counts them (per-CPU
                counters read without summing), so a process that grew in the last moments may read
                a few pages short.
    oom_victim  true when the kernel's OOM killer chose this process (the `oom:mark_victim`
                tracepoint): its SIGKILL is a memory kill, not a timeout or a user's; absent otherwise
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
`threads`, `peak_rss_kb`: its `VmHWM` so far, absent when /proc/<pid>/status has none) adds the threads alive at `at` (their /proc schedstat) to the threads of the process that
have exited since this service started (from the kernel's lines), so the difference between two alive
records of one process is exactly what it used between them; `threads` counts the threads alive. A
long-lived process (a build server, an agent's session, a service) is otherwise seen only when it ends.

A "bazel" record is one Bazel command's profile, summed up: Bazel 9 writes a profile of every command
into its output base (`command-<id>.profile.gz`, the last five kept), and every `push_every_s` each
whole one not yet copied is copied out of the container into `records/bazel/<container>/` and summed
up in its records: `build_id`, `start`, `bazel_version`, `wall_ms`, `phases_ms` (between Bazel's phase
markers), `actions` ({mnemonic: {n, ms}}: every action Bazel processed, cached or run), `critical_path`
(its ten longest parts, [name, ms]) and `critical_path_ms`, `cache_checks` ({n, ms}: remote cache
lookups), `gc_ms`, `file` (the copy, relative to `records/`). The profile is read from the node through
/proc/<pid>/root without following any link the container holds; one that does not unzip to its end
(Bazel still writing it) is left for a later round, one over 64 MB is not copied, one that unzips past
256 MB is copied without a summary (`unread`). The command line that started a Bazel command is in
the records of its client process (`bazel`), at about the same time.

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
a remote node's records (incus/proctime/collect.py). A file is compressed (`.jsonl.gz`, about 12x)
once it is complete: its container is gone, or its host day is over, and it has not been written for
ten minutes; the plain copy in the dropbox is then replaced. A file not written for `dropbox_keep_days`
is deleted from the dropbox, and for `keep_days` from the node.

What it does as root, and nothing more: runs bpftrace with `proctime.bt` (tracepoints; it reads kernel
memory and changes nothing), reads `/proc/<pid>/` (cmdline, stat, cgroup, the threads' schedstat) and
Bazel's profiles under a kept container's `/root/.cache/bazel` (through `/proc/<pid>/root`), writes under `<state_dir>`, and pushes and
deletes files under `/var/lib/org-proctime/` of the one instance `dropbox`. It never enters an
engineer's container and never signals a process.

Known limits: reading `/proc/<pid>/cmdline` can wait on a process whose container thrashes at its
memory limit, and events can then be lost (counted in the `stats` line; the memory watcher ends such
an episode). A process's peak memory
(`peak_rss_kb`) is read in the kernel at `mmput`, where the exiting task's image is still whole.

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
    dropbox_keep_days  3
    max_per_hour   200000       records one container's file takes in a clock hour; the rest are counted and
                                dropped (below). Real files' busiest hour (12-09): 31,665 (a suite run's container)
    host_max_per_hour  1000000  the same for a host slice's file; busiest hour 159,530 (org's own processes)

A file that reaches its hour's cap takes no more records that hour; once the hour is over (or the file
is compressed, or the service stops) one line says what was left out: `{"v": 2, "kind": "dropped",
"records": N, "hour": <its start, epoch s>, "from": <first dropped>, "until": <last dropped>, "cap": C}`
(times when the records were written, not their `end`). The `stats` line counts them as `dropped`. It
keeps one container's runaway (a fork loop) from filling the node's disk and the collector.

`python3 proctime.py [--config FILE] [--check]`; `--check` attaches for a few seconds, writes nothing,
and exits 0 when the kernel answered. One JSON line on stdout (the journal) every five minutes says
how many records were written and how many events were lost. Standard library only, Python 3.7 or
later; needs bpftrace 0.20 or later and a kernel with BTF. Install: `incus/proctime/install.sh`.
"""
from __future__ import annotations

import gzip
import json
import os
import re
import selectors
import shutil
import signal
import stat as stat_mod
import subprocess
import sys
import threading
import time
import zlib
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
    "dropbox_keep_days": 3,
    "max_per_hour": 200_000,
    "host_max_per_hour": 1_000_000,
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
PAGE_KB = (os.sysconf("SC_PAGE_SIZE") // 1024) if hasattr(os, "sysconf") else 4
DELAYS = ("blkio", "swapin", "reclaim", "thrashing", "compact")  # the order of proctime.bt's R line
PROFILE_RE = re.compile(r"command-[0-9a-f-]{36}\.profile\.gz")
PROFILE_MAX_BYTES = 64 << 20     # a profile larger than this, gzipped, is left where it is
SUMMARY_MAX_BYTES = 256 << 20    # and one larger than this, unzipped, is copied without a summary
CRITICAL_KEEP = 10
UNZIP_MAX_BYTES = 1 << 30        # a profile that unzips to more than this is not read
FINISHED_QUIET_S = 600           # a finished file is compressed once it has not been written for this long
SKIPPED: Dict[str, int] = {}     # container/profile -> its size when it was found unfinished or unreadable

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
        self.peak: Dict[int, int] = {}          # pid -> the largest image (pages) its exiting threads have shown, until its first T
        self.oom: Dict[int, float] = {}         # pid -> when the OOM killer chose it, until its exit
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
            if kind == "M" and len(f) == 3:
                pid, pages = int(f[1]), int(f[2])
                st = self.live.get(pid)
                if st is not None:
                    st["pages"] = max(st["pages"], pages)
                else:
                    self.peak[pid] = max(self.peak.get(pid, 0), pages)
            elif kind == "O" and len(f) == 2:
                st = self.live.get(int(f[1]))
                if st is not None:
                    st["oom"] = True
                else:
                    self.oom[int(f[1])] = now
            elif kind == "F" and len(f) == 3:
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
                                   "leader": None, "leader_freed": False, "delay": [0] * len(DELAYS),
                                   "pages": self.peak.pop(pid, 0), "oom": self.oom.pop(pid, None) is not None}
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
        if st["pages"] > 0:
            rec["peak_rss_kb"] = st["pages"] * PAGE_KB
        if st["oom"]:
            rec["oom_victim"] = True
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
        for pid in [k for k, t in self.oom.items() if now - t >= DYING_KEEP_S]:
            del self.oom[pid]  # chosen by the OOM killer but never seen exiting (not one of ours: no T line)
        if len(self.peak) > 10000:
            self.peak.clear()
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
        hwm = None
        try:
            for line in (d / "status").read_text().splitlines():
                if line.startswith("VmHWM:"):
                    hwm = int(line.split()[1])
                    break
        except (OSError, ValueError, IndexError):
            pass
        out.append({"container": file_of(group, now), "record": {
            "v": 2, "kind": "alive", "at": round(now, 3), "start": round(start, 3), "pid": int(n), "ppid": ppid,
            "comm": comm, "argv": clean(argv, cfg["max_args"], cfg["max_arg_chars"]) if argv else None,
            "cpu_ns": cpu, "wait_ns": wait, "threads": threads, **({"peak_rss_kb": hwm} if hwm else {})}})
    return out


def boot_time(proc: Path) -> float:
    for line in (proc / "stat").read_text().splitlines():
        if line.startswith("btime "):
            return float(line.split()[1])
    raise ValueError("no btime in %s/stat" % proc)


# ---------------------------------------------------------------- Bazel's profiles

def open_inside(root_fd: int, parts: List[str], directory: bool) -> int:
    """A descriptor for <root>/<parts...>, following no symbolic link on the way: the tree is a container's,
    and a link planted there must not lead out of it (an absolute link under /proc/<pid>/root resolves on
    the node)."""
    fd = os.dup(root_fd)
    try:
        for i, part in enumerate(parts):
            if part in ("", ".", "..") or "/" in part:
                raise OSError("bad path component %r" % part)
            last = i == len(parts) - 1
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | (os.O_DIRECTORY if directory or not last else 0)
            nfd = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = nfd
        return fd
    except OSError:
        os.close(fd)
        raise


def profiles_in(root_fd: int) -> List[Tuple[List[str], int]]:
    """Bazel's per-command profiles under the container's /root/.cache/bazel: (path parts, size)."""
    out = []
    try:
        base = open_inside(root_fd, ["root", ".cache", "bazel"], True)
    except OSError:
        return out
    try:
        for user in os.listdir(base):
            if not user.startswith("_bazel_"):
                continue
            try:
                ufd = open_inside(base, [user], True)
            except OSError:
                continue
            try:
                for ob in os.listdir(ufd):
                    if not re.fullmatch(r"[0-9a-f]{32}", ob):
                        continue
                    try:
                        obfd = open_inside(ufd, [ob], True)
                    except OSError:
                        continue
                    try:
                        for name in os.listdir(obfd):
                            if PROFILE_RE.fullmatch(name):
                                st = os.stat(name, dir_fd=obfd, follow_symlinks=False)
                                if stat_mod.S_ISREG(st.st_mode):
                                    out.append((["root", ".cache", "bazel", user, ob, name], st.st_size))
                    finally:
                        os.close(obfd)
            finally:
                os.close(ufd)
    finally:
        os.close(base)
    return out


def read_profile(root_fd: int, parts: List[str]) -> Optional[bytes]:
    """The profile's gzip bytes when the file is whole (Bazel writes it while the command runs); None while
    it is not, or when it is larger than PROFILE_MAX_BYTES."""
    try:
        fd = open_inside(root_fd, parts, False)
    except OSError:
        return None
    try:
        if not stat_mod.S_ISREG(os.fstat(fd).st_mode):
            return None
        with os.fdopen(os.dup(fd), "rb") as f:
            raw = f.read(PROFILE_MAX_BYTES + 1)
    finally:
        os.close(fd)
    if len(raw) > PROFILE_MAX_BYTES:
        return None
    return raw if gzip_whole(raw) else None


def gzip_whole(raw: bytes) -> bool:
    """True when the gzip stream reaches its trailer (a file still being written has none) within
    UNZIP_MAX_BYTES of output; the output is thrown away a megabyte at a time."""
    d = zlib.decompressobj(16 + zlib.MAX_WBITS)
    buf, out = raw, 0
    try:
        while buf and not d.eof:
            out += len(d.decompress(buf, 1 << 20))
            buf = d.unconsumed_tail
            if out > UNZIP_MAX_BYTES:
                return False
    except zlib.error:
        return False
    return d.eof


def summarize_profile(gz: bytes) -> Optional[dict]:
    """What the profile says about the command, small: its wall, its phases, the critical path, actions by
    mnemonic, cache checks, garbage collection. None when it does not parse within SUMMARY_MAX_BYTES."""
    try:
        text = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(gz, SUMMARY_MAX_BYTES + 1)
        if len(text) > SUMMARY_MAX_BYTES:
            return None
        doc = json.loads(text)
    except (zlib.error, ValueError):
        return None
    if not isinstance(doc, dict) or not isinstance(doc.get("traceEvents"), list):
        return None
    other = doc.get("otherData") if isinstance(doc.get("otherData"), dict) else {}
    ev = [e for e in doc["traceEvents"] if isinstance(e, dict)]
    ts = [e["ts"] + (e.get("dur") or 0) for e in ev if isinstance(e.get("ts"), (int, float))]
    marks = sorted((e["ts"], str(e.get("name"))) for e in ev if e.get("cat") == "build phase marker" and isinstance(e.get("ts"), (int, float)))
    end = max(ts) if ts else 0
    phases = {}
    for i, (t, name) in enumerate(marks):
        nxt = marks[i + 1][0] if i + 1 < len(marks) else end
        phases[name] = round(max(0, nxt - t) / 1000)
    actions: Dict[str, List[int]] = {}
    for e in ev:
        if e.get("cat") == "action processing":
            m = str((e.get("args") or {}).get("mnemonic") or "?")
            a = actions.setdefault(m, [0, 0])
            a[0] += 1; a[1] += int(e.get("dur") or 0)
    crit = sorted(((str(e.get("name")), int(e.get("dur") or 0)) for e in ev if e.get("cat") == "critical path component"),
                  key=lambda x: -x[1])
    checks = [int(e.get("dur") or 0) for e in ev if e.get("cat") == "remote action cache check"]
    gc = sum(int(e.get("dur") or 0) for e in ev if e.get("cat") == "gc notification")
    start_ms = other.get("profile_start_ts")
    return {"v": 2, "kind": "bazel", "build_id": str(other.get("build_id", ""))[:64],
            "start": round(start_ms / 1000, 3) if isinstance(start_ms, (int, float)) else None,
            "bazel_version": str(other.get("bazel_version", ""))[:40], "wall_ms": round(end / 1000),
            "phases_ms": phases,
            "actions": {m: {"n": a[0], "ms": round(a[1] / 1000)} for m, a in sorted(actions.items(), key=lambda kv: -kv[1][1])},
            "critical_path": [[n[:200], round(d / 1000)] for n, d in crit[:CRITICAL_KEEP]],
            "critical_path_ms": round(sum(d for _, d in crit) / 1000),
            "cache_checks": {"n": len(checks), "ms": round(sum(checks) / 1000)}, "gc_ms": round(gc / 1000)}


def container_pid(cgroot: Path, project: str, name: str) -> Optional[int]:
    """A process of the container, any: /proc/<it>/root is the container's root."""
    for d, _dirs, files in os.walk(str(cgroot / ("lxc.payload.%s_%s" % (project, name)))):
        if "cgroup.procs" in files:
            try:
                with open(os.path.join(d, "cgroup.procs")) as f:
                    pids = f.read().split()
            except OSError:
                continue
            if pids:
                return int(pids[0])
    return None


def collect_profiles(cfg: dict, records: "Records", cgroot: Path = Path("/sys/fs/cgroup"), proc: Path = Path("/proc")) -> int:
    """Copies each whole profile not yet copied out of every kept container (records/bazel/<container>/),
    and writes its summary into the container's records. Returns how many it copied."""
    copied = 0
    try:
        tops = os.listdir(str(cgroot))
    except OSError:
        return 0
    for top in tops:
        name = container_of(top, cfg["project"], cfg["prefix"])
        if name is None:
            continue
        pid = container_pid(cgroot, cfg["project"], name)
        if pid is None:
            continue
        try:
            root_fd = os.open(str(proc / str(pid) / "root"), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        except OSError:
            continue
        try:
            dest = records.dir / "bazel" / name
            for parts, size in profiles_in(root_fd):
                target = dest / parts[-1]
                key = "%s/%s" % (name, parts[-1])
                if target.exists() or size > PROFILE_MAX_BYTES or SKIPPED.get(key) == size:
                    continue
                gz = read_profile(root_fd, parts)
                if gz is None:
                    SKIPPED[key] = size  # tried again only once it has grown (Bazel still writing it)
                    continue
                dest.mkdir(parents=True, exist_ok=True)
                tmp = target.with_name(target.name + ".tmp")
                tmp.write_bytes(gz)
                tmp.rename(target)
                rec = summarize_profile(gz) or {"v": 2, "kind": "bazel", "unread": True}
                rec["file"] = "bazel/%s/%s" % (name, parts[-1])
                records.write([{"container": name, "record": rec}])
                records.mark("bazel/%s/%s" % (name, parts[-1]))
                copied += 1
        finally:
            os.close(root_fd)
    records.settle()
    return copied


# ---------------------------------------------------------------- files and the dropbox

class Records:
    """The records directory: one file a container (or a host slice's day), appended; which paths grew
    since they were last copied; and the finished files' compression. The main thread writes, the
    dropbox's thread copies and compresses: `lock` keeps them apart."""

    def __init__(self, directory: Path, max_per_hour: float = DEFAULTS["max_per_hour"],
                 host_max_per_hour: float = DEFAULTS["host_max_per_hour"]):
        self.dir = directory
        self.files: Dict[str, object] = {}
        self.caps = (max_per_hour, host_max_per_hour)
        self.hourly: Dict[str, List[float]] = {}  # name -> [hour, written, dropped, first dropped, last dropped]
        self.dropped = 0
        self.grew: set = set()  # paths relative to `dir`
        self.lock = threading.RLock()

    def write(self, items: List[dict], now: Optional[float] = None) -> None:
        now = time.time() if now is None else now
        hour = int(now // 3600)
        with self.lock:
            for it in items:
                name = it["container"]
                h = self.hourly.get(name)
                if h is None or h[0] != hour:
                    if h is not None:
                        self._said_dropped(name)
                    h = self.hourly[name] = [hour, 0, 0, 0.0, 0.0]
                if h[1] >= self.caps[1 if name.startswith("host-") else 0]:
                    if not h[2]:
                        h[3] = now
                    h[2] += 1
                    h[4] = now
                    self.dropped += 1
                    continue
                h[1] += 1
                self._line(name, it["record"])

    def _line(self, name: str, record: dict) -> None:
        f = self.files.get(name)
        if f is None:
            f = self.files[name] = open(str(self.dir / (name + ".jsonl")), "a", encoding="utf-8")
        f.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
        self.grew.add(name + ".jsonl")

    def _said_dropped(self, name: str) -> None:
        """The line saying what a file's hour left out, if it left anything out; the hour is then forgotten."""
        h = self.hourly.pop(name, None)
        if h and h[2]:
            self._line(name, {"v": 2, "kind": "dropped", "records": int(h[2]), "hour": int(h[0]) * 3600,
                              "from": round(h[3], 3), "until": round(h[4], 3),
                              "cap": self.caps[1 if name.startswith("host-") else 0]})

    def mark(self, rel: str) -> None:
        with self.lock:
            self.grew.add(rel)

    def settle(self, now: Optional[float] = None) -> None:
        hour = int((time.time() if now is None else now) // 3600)
        with self.lock:
            for name in [n for n, h in self.hourly.items() if h[0] != hour]:
                self._said_dropped(name)
            for f in self.files.values():
                f.flush()
            if len(self.files) > 64:  # containers long gone: their files are reopened if they ever write again
                self._close_files()

    def close(self) -> None:
        """At the service's stop: what this hour dropped is said, then every file is closed."""
        with self.lock:
            for name in [n for n, h in self.hourly.items() if h[2]]:
                self._said_dropped(name)
            self._close_files()

    def _close_files(self) -> None:
        with self.lock:
            for f in self.files.values():
                f.close()
            self.files = {}

    def take_grown(self) -> List[str]:
        with self.lock:
            names, self.grew = sorted(self.grew), set()
        return names

    def compress(self, name: str) -> Optional[str]:
        """<name>.jsonl to <name>.jsonl.gz, once nothing will be added to it. Returns the new relative path."""
        with self.lock:
            self._said_dropped(name)
            f = self.files.pop(name, None)
            if f is not None:
                f.close()
            src = self.dir / (name + ".jsonl")
            dst = self.dir / (name + ".jsonl.gz")
            tmp = self.dir / (name + ".jsonl.gz.tmp")
            try:
                with open(str(src), "rb") as i, gzip.open(str(tmp), "wb", compresslevel=6) as o:
                    shutil.copyfileobj(i, o)
                tmp.rename(dst)
                src.unlink()
            except OSError:
                try:
                    tmp.unlink()
                except OSError:
                    pass
                return None
            self.grew.discard(name + ".jsonl")
            self.grew.add(name + ".jsonl.gz")
            return name + ".jsonl.gz"

    def finished(self, now: float, cgroot: Path, project: str) -> List[str]:
        """Names whose file is complete: a container that no longer exists, a host day that is over; quiet
        for FINISHED_QUIET_S either way."""
        out = []
        today = time.strftime("%Y%m%d", time.localtime(now))
        for path in self.dir.glob("*.jsonl"):
            name = path.name[:-len(".jsonl")]
            try:
                if now - path.stat().st_mtime < FINISHED_QUIET_S:
                    continue
            except OSError:
                continue
            m = re.fullmatch(r"host-.*-([0-9]{8})", name)
            if m:
                if m.group(1) < today:
                    out.append(name)
            elif not (cgroot / ("lxc.payload.%s_%s" % (project, name))).exists():
                out.append(name)
        return out


class Dropbox:
    """Copies what grew into the dropbox instance, compresses finished files, deletes old ones: in a thread
    of its own, so that a slow Incus or a slow container never keeps the kernel's lines waiting."""

    def __init__(self, cfg: dict, records: Records, say: Callable[[dict], None], cgroot: Path = Path("/sys/fs/cgroup")):
        self.cfg, self.records, self.say, self.cgroot = cfg, records, say, cgroot
        self.failed: Optional[str] = None
        self.removed: set = set()  # paths already deleted from the dropbox for their age

    def incus(self, args: List[str]) -> Optional[str]:
        try:
            p = subprocess.run(list(self.cfg["incus"]) + args + ["--project", self.cfg["project"]], stdin=subprocess.DEVNULL,
                               capture_output=True, timeout=INCUS_TIMEOUT_S)
        except (OSError, subprocess.TimeoutExpired) as e:
            return str(e)[:200]
        return None if p.returncode == 0 else p.stderr.decode("utf-8", "replace").strip()[-200:]

    def boxed(self, rel: str) -> str:
        return "%s%s/%s" % (self.cfg["dropbox"], BOX_DIR, rel)

    def push(self) -> None:
        box = self.cfg["dropbox"]
        again = []
        for rel in self.records.take_grown():
            path = self.records.dir / rel
            if not path.exists():
                continue
            err = self.incus(["file", "push", "-p", "--mode", "0644", str(path), self.boxed(rel)]) if box else None
            if err is not None:
                again.append(rel)
                if err != self.failed:  # said once a cause, not once a file a round
                    self.failed = err
                    self.say({"event": "push-failed", "dropbox": box, "error": err})
            elif rel.endswith(".jsonl.gz"):
                self.incus(["file", "delete", self.boxed(rel[:-3])])  # its plain twin, if it was copied before
        with self.records.lock:
            self.records.grew.update(again)
        if not again:
            self.failed = None

    def compress(self, now: float) -> None:
        for name in self.records.finished(now, self.cgroot, self.cfg["project"]):
            self.records.compress(name)

    def sweep(self, now: float) -> None:
        keep = now - 86400.0 * float(self.cfg["keep_days"])
        box_keep = now - 86400.0 * float(self.cfg["dropbox_keep_days"])
        try:
            paths = [p for p in self.records.dir.rglob("*") if p.is_file() and not p.name.endswith(".tmp")]
        except OSError:
            return
        for path in paths:
            rel = str(path.relative_to(self.records.dir))
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            if mtime < keep:
                try:
                    path.unlink()
                except OSError:
                    continue
            if mtime < box_keep and self.cfg["dropbox"] and rel not in self.removed:
                self.incus(["file", "delete", self.boxed(rel)])
                self.removed.add(rel)  # once: a copy already gone answers with an error, and that is fine

    def loop(self, stop: threading.Event) -> None:
        last_sweep = 0.0
        while not stop.wait(float(self.cfg["push_every_s"])):
            now = time.time()
            try:
                collect_profiles(self.cfg, self.records, self.cgroot)
            except Exception as e:  # noqa: BLE001  a container's odd tree must not stop the copying
                self.say({"event": "profiles-failed", "error": str(e)[:200]})
            self.compress(now)
            self.push()
            if now - last_sweep >= 3600:
                last_sweep = now
                self.sweep(now)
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
    for key in ("keep_days", "max_args", "max_arg_chars", "free_wait_s", "push_every_s", "alive_every_s", "dropbox_keep_days",
                "max_per_hour", "host_max_per_hour"):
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
        records = Records(directory, cfg["max_per_hour"], cfg["host_max_per_hour"])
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
            say({"event": "stats", "lost": lost, "tracked": len(tracker.cmd), "dying": len(tracker.dying),
                 "dropped": records.dropped if records is not None else 0, **tracker.counts})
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
