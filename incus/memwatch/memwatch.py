#!/usr/bin/env python3
"""memwatch: on one node, as root, find an engineer's container that thrashes at its memory limit and kill its
largest process, so that the engineer sees an ordinary `Killed` and the run carries on.

A container at `memory.max` whose memory is nearly all anonymous can thrash instead of being
OOM-killed: the kernel keeps evicting the few file pages left (the programs' own code), every
process waits on the disk, nothing dies, and the host's disk saturates (run 332, 2026-12-08:
`full avg60` 70 % for two hours, `memory.events` `max` 15 million, `oom_kill` 0). This watcher
reads, from the host and never from inside the container, each container's

    <root>/lxc.payload.<project>_org-eng-*/memory.pressure   the line `full ... avg60=X`
    <root>/lxc.payload.<project>_org-eng-*/memory.events     the lines `max N` and `oom_kill N`

every `interval_s`, and calls the container thrashing when `full avg60` has stayed at or above
`full_avg60_pct` for `window_s` while `max` rose and `oom_kill` did not (a rising `oom_kill` is the
kernel doing the job itself). It then sends SIGKILL to the process of the container with the
largest RSS, never the container's PID 1, never the runner (`python3 -m org engineer run`), never
`claude`; once per episode, then it waits `cooldown_s` before judging that container again. With
`kill` false it only records. Each judgement (a kill, a kill it could not make, nothing to kill)
is an event.

What it writes: one JSON line per event on stdout (the journal) and in `<state_dir>/events.jsonl`,
and the container's state in the Incus key `user.org.memwatch` on the instance (through the local
Incus socket, `incus config set`), which is how `org` on `org-main` reads it for a container on
any node (`incus list` returns the key). The key's value is JSON:

    v           1
    at          when it was written, seconds since the epoch
    state       "thrashing" from the judgement until `full avg60` falls below the threshold, else "ok"
    full_avg60  the last `full avg60` read, in percent
    peak        memory.peak in bytes, or null (so `org peek` has a peak for a remote node's run)
    limit       memory.max in bytes, or null
    oom_kill    memory.events `oom_kill`
    mode        "kill" or "detect"
    events      the last five events, oldest first

What it may do as root, and nothing more: read files under `<root>/lxc.payload.<project>_org-eng-*`
and `/proc/<pid>/` for the pids listed in them, send SIGKILL to such a pid (checked to be in that
container's cgroup again just before, through a pidfd so a reused pid cannot be hit), append to
`<state_dir>/events.jsonl`, and set the one key `user.org.memwatch` on those instances.

Configuration: `/etc/org-memwatch.json` (or `--config`), every key optional:

    interval_s       10      seconds between reads (at most 30)
    full_avg60_pct   30      the threshold on `full avg60`, percent
    window_s         300     how long it must hold
    cooldown_s       180     after an event, how long the container is not judged
    kill             true    false: detect only
    project          "user-2000"  the Incus project of the engineers' containers (`org`'s, uid 2000)
    report           true    set the Incus key
    report_every_s   600     rewrite the key at least this often while it holds a container
    state_dir        "/var/lib/org-memwatch"

`python3 memwatch.py [--config FILE] [--root DIR] [--proc DIR] [--once] [--dry-run]`;
`--dry-run` never signals and never calls Incus, it says what it would do.
Standard library only, Python 3.7 or later. Install: `incus/memwatch/install.sh`.
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

DEFAULTS = {
    "interval_s": 10,
    "full_avg60_pct": 30.0,
    "window_s": 300,
    "cooldown_s": 180,
    "kill": True,
    "project": "user-2000",
    "report": True,
    "report_every_s": 600,
    "state_dir": "/var/lib/org-memwatch",
    "incus": ["incus"],
}
KEY = "user.org.memwatch"
PREFIX = "org-eng-"
NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")  # an Incus instance name: no `_`, no `/`, no `.`
PROJECT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")
KEEP_EVENTS = 5
CMDLINE_TIMEOUT_S = 5.0  # /proc/<pid>/cmdline takes the process's mmap lock, which a thrashing process may hold
REPORT_TIMEOUT_S = 20.0
PEAK_STEP = 64 * 1024 * 1024  # a peak this much above the last one written is written again


# ---------------------------------------------------------------- the kernel's files


def read(path: Path, limit: int = 65536) -> Optional[str]:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read(limit)
    except (OSError, ValueError):
        return None


def number(text: Optional[str]) -> Optional[int]:
    text = (text or "").strip()
    return int(text) if re.fullmatch(r"[0-9]{1,20}", text) else None


def keyed(text: Optional[str], key: str) -> Optional[int]:
    """The number on the line `key N` of memory.events."""
    for row in (text or "").splitlines():
        words = row.split()
        if len(words) == 2 and words[0] == key:
            return number(words[1])
    return None


def pressure(text: Optional[str], kind: str = "full", field: str = "avg60") -> Optional[float]:
    """`avg60` of the line `full avg10=.. avg60=.. avg300=.. total=..` of memory.pressure, in percent."""
    for row in (text or "").splitlines():
        words = row.split()
        if words[:1] != [kind]:
            continue
        for word in words[1:]:
            k, _, v = word.partition("=")
            if k == field:
                try:
                    value = float(v)
                except ValueError:
                    return None
                return value if value == value and value >= 0 else None
    return None


def containers(root: Path, project: str) -> Dict[str, Path]:
    """The engineers' containers' cgroup directories, by instance name: only `lxc.payload.<project>_org-eng-*`."""
    head = "lxc.payload.%s_" % project
    found = {}
    try:
        entries = list(os.scandir(root))
    except OSError:
        return {}
    for entry in entries:
        if not entry.name.startswith(head + PREFIX):
            continue
        name = entry.name[len(head):]
        if NAME_RE.fullmatch(name) and entry.is_dir(follow_symlinks=False):
            found[name] = Path(entry.path)
    return found


def pids_in(directory: Path) -> List[int]:
    """Every pid in the container's cgroup and the cgroups below it (its init.scope, its services, its nested ones)."""
    pids = set()
    for top, dirs, files in os.walk(directory, followlinks=False):
        text = read(Path(top) / "cgroup.procs", 1 << 22) if "cgroup.procs" in files else None
        for row in (text or "").split():
            if row.isdigit():
                pids.add(int(row))
    return sorted(pids)


# ---------------------------------------------------------------- processes


def _status(proc: Path, pid: int) -> dict:
    """Name, RSS in bytes and NSpid from /proc/<pid>/status, which does not take the process's mmap lock."""
    text = read(proc / str(pid) / "status")
    out = {"pid": pid, "name": None, "rss": None, "nspid": []}
    for row in (text or "").splitlines():
        key, _, value = row.partition(":")
        value = value.strip()
        if key == "Name":
            out["name"] = value[:64]
        elif key == "VmRSS":
            words = value.split()
            if words and words[0].isdigit():
                out["rss"] = int(words[0]) * 1024
        elif key == "NSpid":
            out["nspid"] = [int(w) for w in value.split() if w.isdigit()]
    return out


def _cmdline(proc: Path, pid: int) -> Optional[List[str]]:
    """The process's argv, or None when it could not be read in CMDLINE_TIMEOUT_S (the read waits on its mmap lock)."""
    box: dict = {}

    def go():
        try:
            with open(proc / str(pid) / "cmdline", "rb") as f:
                box["data"] = f.read(8192)
        except OSError as e:
            box["error"] = e

    t = threading.Thread(target=go, daemon=True)
    t.start()
    t.join(CMDLINE_TIMEOUT_S)
    if "data" not in box:
        return None
    return [w.decode("utf-8", "replace") for w in box["data"].split(b"\0") if w]


def spared(argv: List[str], name: Optional[str]) -> Optional[str]:
    """Why a process is never killed, or None: `claude`, or the runner `python3 -m org engineer run`."""
    base = [os.path.basename(a) for a in argv]
    if name == "claude" or (base and base[0] == "claude") or any(b == "claude" for b in base[:2]) \
            or any("claude-code" in a or "/.claude/" in a for a in argv[:2]):
        return "claude"
    for i in range(len(argv) - 3):
        if argv[i] == "-m" and argv[i + 1] == "org" and argv[i + 2] == "engineer" and argv[i + 3] == "run":
            return "the runner"
    return None


def candidates(directory: Path, proc: Path) -> List[dict]:
    """The container's processes, largest RSS first, without its PID 1 (the one at the container's own level of
    pid namespaces whose pid there is 1). A nested container's PID 1 (Docker's) stays a candidate."""
    procs = [_status(proc, pid) for pid in pids_in(directory)]
    procs = [p for p in procs if p["rss"] and p["nspid"]]
    if not procs:
        return []
    level = min(len(p["nspid"]) for p in procs)
    procs = [p for p in procs if not (len(p["nspid"]) == level and p["nspid"][-1] == 1)]
    return sorted(procs, key=lambda p: (-p["rss"], p["pid"]))


def choose(directory: Path, proc: Path) -> Tuple[Optional[dict], List[str]]:
    """The process to kill and, for the record, what was passed over and why."""
    passed = []
    for p in candidates(directory, proc):
        argv = _cmdline(proc, p["pid"])
        if argv is None:
            passed.append("%d %s: its command line did not answer" % (p["pid"], p["name"]))
            continue
        if not argv:
            continue  # a zombie or a process going away
        why = spared(argv, p["name"])
        if why:
            passed.append("%d %s: %s" % (p["pid"], p["name"], why))
            continue
        p["cmd"] = " ".join(argv)[:160]
        return p, passed
    return None, passed


def signal_kill(pid: int, directory: Path) -> Optional[str]:
    """SIGKILL to the pid if it is still in the container's cgroup; None when sent, else why not.

    Through a pidfd where Python and the kernel have one: the pid is held from before the check,
    so a pid reused in between cannot be the one signalled."""
    fd = None
    try:
        if hasattr(os, "pidfd_open"):
            try:
                fd = os.pidfd_open(pid)
            except OSError as e:
                return "the process is gone (%s)" % e.strerror
        if pid not in pids_in(directory):
            return "the process left the container's cgroup"
        if fd is not None and hasattr(signal, "pidfd_send_signal"):
            signal.pidfd_send_signal(fd, signal.SIGKILL)
        else:
            os.kill(pid, signal.SIGKILL)
        return None
    except OSError as e:
        return "kill failed: %s" % (e.strerror or e)
    finally:
        if fd is not None:
            os.close(fd)


# ---------------------------------------------------------------- the watcher


class Watcher:
    """The judgement, one container at a time. `tick(now)` reads every container once and acts."""

    def __init__(self, cfg: dict, root: Path, proc: Path, dry_run: bool = False,
                 kill: Callable[[int, Path], Optional[str]] = signal_kill,
                 report: Optional[Callable[[str, str, str], Optional[str]]] = None,
                 out: Callable[[dict], None] = None):
        self.cfg = dict(DEFAULTS, **(cfg or {}))
        self.cfg["interval_s"] = max(1, min(30, float(self.cfg["interval_s"])))
        self.root, self.proc, self.dry_run = Path(root), Path(proc), dry_run
        self._kill = kill
        self._report = report if report is not None else self.incus_set
        self.out = out or (lambda event: None)
        self.seen: Dict[str, dict] = {}

    # ----- one container

    def _streak_reset(self, s: dict, t: float, mx, oom) -> None:
        s.update(since=None, max0=mx, oom0=oom)


    def judge(self, name: str, directory: Path, t: float) -> Optional[dict]:
        """Read one container and act on it; the event, when there was one."""
        cfg = self.cfg
        s = self.seen.setdefault(name, {"since": None, "max0": None, "oom0": None, "last_at": None, "cool_until": 0.0,
                                        "state": "ok", "events": [], "written": None, "full": None})
        texts = {f: read(directory / f) for f in ("memory.pressure", "memory.events", "memory.peak", "memory.max")}
        full = pressure(texts["memory.pressure"])
        mx, oom = keyed(texts["memory.events"], "max"), keyed(texts["memory.events"], "oom_kill")
        s.update(full=full, peak=number(texts["memory.peak"]), limit=number(texts["memory.max"]), oom=oom)
        gap = s["last_at"] is not None and t - s["last_at"] > max(3 * cfg["interval_s"], 90)
        s["last_at"] = t
        high = full is not None and full >= float(cfg["full_avg60_pct"])
        if not high:
            s["state"] = "ok"
        event = None
        if full is None or mx is None or oom is None:
            self._streak_reset(s, t, mx, oom)  # not read is not thrashing
        elif t < s["cool_until"]:
            self._streak_reset(s, t, mx, oom)  # an episode was acted on: its pressure average is still falling
        elif not high or gap or s["oom0"] is None or oom > s["oom0"] or s["since"] is None:
            # Below the threshold, a hole in the readings, the kernel killing for memory itself, or the
            # first reading at the threshold: the window starts again, from this reading.
            self._streak_reset(s, t, mx, oom)
            s["since"] = t if high else None
        elif t - s["since"] >= float(cfg["window_s"]) and mx > (s["max0"] or 0) and oom == s["oom0"]:
            s["state"] = "thrashing"
            event = self.act(name, directory, t, s, mx)
            s["cool_until"] = t + float(cfg["cooldown_s"])
            self._streak_reset(s, t, mx, oom)
        return event

    def act(self, name: str, directory: Path, t: float, s: dict, mx: int) -> dict:
        event = {"at": round(t, 1), "container": name, "full_avg60": s["full"], "since": round(s["since"], 1),
                 "max_events": mx - (s["max0"] or 0), "memory_bytes": number(read(directory / "memory.current")),
                 "limit_bytes": s["limit"]}
        victim, passed = choose(directory, self.proc)
        if passed:
            event["passed_over"] = passed[:5]
        if victim is None:
            event.update(action="none", why="no process to kill: none but PID 1, the runner and claude")
        else:
            event.update(pid=victim["pid"], name=victim["name"], cmd=victim["cmd"], rss_bytes=victim["rss"])
            if not self.cfg["kill"]:
                event["action"] = "detect-only"
            elif self.dry_run:
                event["action"] = "would-kill"
            else:
                why = self._kill(victim["pid"], directory)
                event["action"] = "killed" if why is None else "kill-failed"
                if why:
                    event["why"] = why
        s["events"] = (s["events"] + [event])[-KEEP_EVENTS:]
        self.out(event)
        return event

    # ----- what org reads

    def value(self, name: str, t: float) -> str:
        s = self.seen[name]
        return json.dumps({"v": 1, "at": round(t, 1), "state": s["state"], "full_avg60": s["full"], "peak": s.get("peak"),
                           "limit": s.get("limit"), "oom_kill": s.get("oom"),
                           "mode": "kill" if self.cfg["kill"] else "detect", "events": s["events"]},
                          separators=(",", ":"), sort_keys=True)

    def due(self, name: str, t: float, event) -> bool:
        s, w = self.seen[name], self.seen[name]["written"]
        if event is not None or w is None or w["state"] != s["state"]:
            return True
        if t - w["at"] >= float(self.cfg["report_every_s"]):
            return True
        return s.get("peak") is not None and s["peak"] >= (w["peak"] or 0) + PEAK_STEP

    def incus_set(self, project: str, name: str, value: str) -> Optional[str]:
        args = list(self.cfg["incus"]) + ["config", "set", name, "%s=%s" % (KEY, value), "--project", project]
        try:
            p = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=REPORT_TIMEOUT_S)
        except (OSError, subprocess.TimeoutExpired) as e:
            return str(e)[:200]
        return None if p.returncode == 0 else p.stderr.decode("utf-8", "replace").strip()[-200:]

    def tick(self, t: Optional[float] = None) -> List[dict]:
        t = time.time() if t is None else t
        found = containers(self.root, self.cfg["project"])
        for gone in set(self.seen) - set(found):
            del self.seen[gone]
        events = []
        for name, directory in sorted(found.items()):
            try:
                event = self.judge(name, directory, t)
            except Exception as e:  # one container's oddity must not stop the watch of the others
                self.out({"at": round(t, 1), "container": name, "action": "error", "why": "%s: %s" % (type(e).__name__, e)})
                continue
            if event:
                events.append(event)
            if self.cfg["report"] and not self.dry_run and self.due(name, t, event):
                s = self.seen[name]
                why = self._report(self.cfg["project"], name, self.value(name, t))
                if why is None:
                    s["written"] = {"at": t, "state": s["state"], "peak": s.get("peak")}
                else:
                    # Tried again in a minute, or at the next event or change of state: not at every reading.
                    s["written"] = {"at": t - float(self.cfg["report_every_s"]) + 60, "state": s["state"], "peak": s.get("peak")}
                    self.out({"at": round(t, 1), "container": name, "action": "report-failed", "why": why})
        return events


# ---------------------------------------------------------------- the program


def load_config(path: Optional[str]) -> dict:
    path = path or "/etc/org-memwatch.json"
    text = read(Path(path))
    if text is None:
        return dict(DEFAULTS)
    data = json.loads(text)
    if not isinstance(data, dict):
        raise SystemExit("memwatch: %s is not a JSON object" % path)
    unknown = set(data) - set(DEFAULTS)
    if unknown:
        raise SystemExit("memwatch: %s has unknown keys: %s" % (path, ", ".join(sorted(unknown))))
    cfg = dict(DEFAULTS, **data)
    if not PROJECT_RE.fullmatch(str(cfg["project"])):
        raise SystemExit("memwatch: project %r is not a plain name" % cfg["project"])
    return cfg


def main(argv: List[str]) -> int:
    import argparse

    ap = argparse.ArgumentParser(description="Kill the largest process of an engineer's container that thrashes at its memory limit.")
    ap.add_argument("--config", help="default /etc/org-memwatch.json")
    ap.add_argument("--root", default="/sys/fs/cgroup", help="the cgroup root (a fake tree for a dry run)")
    ap.add_argument("--proc", default="/proc")
    ap.add_argument("--once", action="store_true", help="read every container once and exit")
    ap.add_argument("--dry-run", action="store_true", help="never signal, never call Incus: say what it would do")
    a = ap.parse_args(argv)
    cfg = load_config(a.config)
    state = Path(cfg["state_dir"])

    def out(event: dict) -> None:
        line = json.dumps(event, separators=(",", ":"), sort_keys=True)
        print(line, flush=True)
        if a.dry_run:
            return
        try:
            state.mkdir(parents=True, exist_ok=True)
            with open(state / "events.jsonl", "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError as e:
            print("memwatch: cannot write %s: %s" % (state / "events.jsonl", e), file=sys.stderr, flush=True)

    w = Watcher(cfg, Path(a.root), Path(a.proc), dry_run=a.dry_run, out=out)
    print("memwatch: watching %s/lxc.payload.%s_%s*: full avg60 >= %s%% for %ss with `max` rising -> %s; every %ss, cooldown %ss"
          % (a.root, cfg["project"], PREFIX, cfg["full_avg60_pct"], cfg["window_s"],
             "kill the largest process" if cfg["kill"] else "record only (detect-only)", w.cfg["interval_s"], cfg["cooldown_s"]),
          flush=True)
    while True:
        started = time.monotonic()
        w.tick()
        if a.once:
            return 0
        time.sleep(max(0.5, w.cfg["interval_s"] - (time.monotonic() - started)))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
