#!/usr/bin/env python3
"""collect: on org-main, as the org user, bring every node's per-process records home and sum them up.

Each node's `org-proctime.service` (proctime.py beside this file) writes its records and copies them
into that node's `org-cache` container. This program, run every hour (`install-collect.sh` installs a
user timer), does three things:

1. **Pull.** For this machine and every Incus remote of the user, it lists
   `/var/lib/org-proctime/` in the remote's `org-cache` (`incus exec ... find`) and pulls each file whose
   size differs from the copy here into `<into>/<node>/` (a plain file grows; a compressed one is
   written once and replaces its plain twin). A node that is off is skipped. Files here older than
   `--keep-days` (30) are deleted.

2. **A summary for each finished run.** When an engineer's container file is compressed (the container
   is gone, so the file is whole) and the ledger has that run (`<runs>/<run>/`), it writes
   `<runs>/<run>/proctime.json`: CPU, the wait for a core and the kernel's delays in total and by
   program, and Bazel's commands summed up (actions by mnemonic, the critical path). Small, no command
   lines beyond program names: it is what is kept once the records age out.

3. **The ranking.** `--ranking FILE` (the desk's `proctime/ranking.md`) is rewritten from the last
   `--days` (7) of records, finished and in flight, on all nodes: CPU-hours by program across
   engineers' containers, Bazel's action time by mnemonic and its critical-path time, and org's own
   processes on the nodes (`host-*`). A process that lives across the window's start counts only what
   it used inside it (its "alive" lines).

Memory: each file is read as a stream and only sums are kept (below, "reading records"): about 30 MB on
1.1 GB of records, where holding them took 1.4 GB.

Standard library only. `python3 collect.py --into DIR [--runs DIR] [--ranking FILE] [--local-name vm]`.
"""
from __future__ import annotations

import argparse
import collections
import gzip
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Dict, Iterable, Iterator, List, Optional, Tuple

BOX = "org-cache"
BOX_DIR = "/var/lib/org-proctime"
REL_RE = re.compile(r"(?:[A-Za-z0-9][A-Za-z0-9._-]{0,127}|bazel/[a-z0-9-]{1,63}/command-[0-9a-f-]{36}\.profile\.gz)")
TIMEOUT_S = 300
INTERPRETERS = {"bash", "sh", "dash", "python3", "python", "timeout", "nohup", "env", "time", "nice", "setsid", "flock",
                "xargs", "stdbuf"}


# ---------------------------------------------------------------- pulling

def run(args: List[str], timeout: float = TIMEOUT_S) -> Tuple[int, str]:
    try:
        p = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)
    return p.returncode, p.stdout.decode("utf-8", "replace") if p.returncode == 0 else p.stderr.decode("utf-8", "replace")


def remotes(local_name: str) -> List[Tuple[str, str]]:
    """(node name, prefix for incus) for this machine and every Incus remote of the user."""
    out = [(local_name, "")]
    code, text = run(["incus", "remote", "list", "--format", "json"], 60)
    if code == 0:
        try:
            for name, r in sorted(json.loads(text).items()):
                if r.get("Protocol") == "incus" and name != "local" and not str(r.get("Addr", "")).startswith("unix:"):
                    out.append((name, name + ":"))
        except (ValueError, AttributeError):
            pass
    return out


def listing(text: str) -> Dict[str, int]:
    """`find -printf '%P\\t%s\\n'` to {relative path: size}, refusing any path that is not one the service writes."""
    out = {}
    for line in text.splitlines():
        rel, _, size = line.partition("\t")
        if REL_RE.fullmatch(rel) and size.isdigit():
            out[rel] = int(size)
    return out


def pull(node: str, prefix: str, into: Path) -> Tuple[int, Optional[str]]:
    """Pulls what changed from one node's dropbox. Returns (files pulled, error or None)."""
    code, text = run(["incus", "exec", prefix + BOX, "--", "find", BOX_DIR, "-type", "f", "-printf", "%P\\t%s\\n"], 120)
    if code != 0:
        return 0, text.strip()[-200:] or "find failed"
    there = listing(text)
    home = into / node
    pulled = 0
    for rel, size in sorted(there.items()):
        dest = home / rel
        try:
            if dest.stat().st_size == size:
                continue
        except OSError:
            pass
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".part")
        code, err = run(["incus", "file", "pull", "%s%s%s/%s" % (prefix, BOX, BOX_DIR, rel), str(tmp)])
        if code != 0:
            try:
                tmp.unlink()
            except OSError:
                pass
            continue
        tmp.rename(dest)
        pulled += 1
        if rel.endswith(".jsonl.gz"):
            try:
                (home / rel[:-3]).unlink()
            except OSError:
                pass
    return pulled, None


def expire(into: Path, keep_days: float, now: float) -> int:
    gone = 0
    for p in into.rglob("*"):
        try:
            if p.is_file() and now - p.stat().st_mtime > keep_days * 86400:
                p.unlink()
                gone += 1
        except OSError:
            pass
    return gone


# ---------------------------------------------------------------- reading records
#
# A week of records is gigabytes, and org-main shares its memory with engineers' slots: nothing here holds a
# file's records. A file is read as a stream, three times (`Process`): the first two passes keep only the
# processes that wrote "alive" lines (they live 10 minutes or more, so there are few), the third sums every
# other process as it goes. The sums are made in the order the records first name each process, exactly as
# when the whole file was in a list, so the summaries and the ranking are the same to the byte.

PID_RE = re.compile(r'"pid":\s*(-?\d+)')
SETTLE_S = 120  # an exit-only process is summed once the records have moved this far past its last line (lines come
#                 at most ~11 s late, free_wait_s; two lines of one process were seen 0.02 s apart at most)
KEEP = ("kind", "cpu_ns", "wait_ns", "elapsed_ns", "delay", "pre")  # and its name, not its command line


def lines(path: Path, want: Optional[Callable[[str], bool]] = None) -> Iterator[dict]:
    """The records of a file, gzip or plain, one line at a time; with `want`, only the lines it takes (a cheap
    test of the text before the JSON is parsed)."""
    opener = gzip.open if path.name.endswith(".gz") else open
    try:
        with opener(str(path), "rt", encoding="utf-8", errors="replace") as f:
            for line in f:
                if want is not None and not want(line):
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    continue  # the last line of a file being written may be cut
                if isinstance(r, dict):
                    yield r
    except (OSError, EOFError):
        return


def name_of(r: dict) -> str:
    """A program's name for grouping: the executable, or for an interpreter the script it runs."""
    a = r.get("argv") or []
    if not a:
        return "[%s]" % r.get("comm", "?")
    b = os.path.basename(str(a[0]))
    if b in INTERPRETERS or re.fullmatch(r"python3\.\d+", b):
        if "-c" in a[1:3] and b not in ("python3", "python"):
            return "%s -c" % b  # an inline script: its text is no name
        rest = [x for x in a[1:] if not str(x).startswith("-") and not re.fullmatch(r"\d+[smh]?", str(x))]
        if rest and b in ("python3", "python") and len(a) > 2 and a[1] == "-m":
            return "%s -m %s" % (b, a[2])
        return "%s %s" % (b, os.path.basename(str(rest[0]))[:60]) if rest else b
    return b[:60]


def point(r: dict) -> Optional[Tuple[Tuple[object, int], dict]]:
    """A process line as (its process's key, the fields the sums read), or None for a line that is not one."""
    kind = r.get("kind", "exit")
    if kind == "bazel":
        return None
    if kind == "alive":
        t, start = r.get("at"), r.get("start")
    else:
        t = r.get("end")
        start = t - r.get("elapsed_ns", 0) / 1e9 if isinstance(t, (int, float)) else None
    if not isinstance(t, (int, float)) or not isinstance(start, (int, float)):
        return None
    p = {k: r[k] for k in KEEP if k in r}
    p["_t"], p["_start"], p["_name"] = t, start, name_of(r)
    return (r.get("pid", 0), int(start // 2)), p


def entry_of(points: List[dict], lo: float, hi: float) -> Optional[dict]:
    """What one process used inside [lo, hi], from its lines in the order they were read."""
    points.sort(key=lambda p: p["_t"])
    inside = [p for p in points if lo <= p["_t"] <= hi]
    if not inside:
        return None
    before = [p for p in points if p["_t"] < lo]
    last = inside[-1]
    if before:
        base = before[-1]
    elif points[0]["_start"] < lo and inside[0].get("kind") == "alive":
        base = inside[0]
    else:
        base = None
    cpu = last.get("cpu_ns", 0) - (base.get("cpu_ns", 0) if base else 0)
    wait = last.get("wait_ns", 0) - (base.get("wait_ns", 0) if base else 0)
    ended = last.get("kind", "exit") == "exit"
    return {"name": last["_name"], "cpu_ns": max(0, cpu), "wait_ns": max(0, wait), "ended": ended,
            "elapsed_ns": last.get("elapsed_ns", 0) if ended and base is None else 0,
            "delay": last.get("delay") or {} if ended and base is None else {}, "pre": bool(last.get("pre"))}


def stream_usage(read: Callable[[Optional[Callable[[str], bool]]], Iterable[dict]], lo: float, hi: float,
                 seen: Optional[Callable[[dict], None]] = None) -> Iterator[dict]:
    """One entry a process (what it used inside [lo, hi], from its exit line and alive lines; a process whose
    first line inside the window is an alive line, started before the window, counts from that line), and one
    {"bazel": record} a Bazel command that started inside it, in the order of the process's (or command's)
    first line. `read(want)` reads the records anew each time it is called. `seen` is shown every record of
    the last pass.

    Memory: the lines of processes that wrote alive lines, and the exit-only processes of the last SETTLE_S
    seconds of records (a process's lines are written within seconds of each other: two exit lines of one
    process, seen on real records, are next to each other)."""
    long_keys = set()
    for r in read(lambda line: "alive" in line):
        if r.get("kind") == "alive":
            pt = point(r)
            if pt:
                long_keys.add(pt[0])
    long: Dict[Tuple[object, int], List[dict]] = {}
    if long_keys:
        pids = {k[0] for k in long_keys}
        exact = all(isinstance(p, int) and not isinstance(p, bool) and p > 0 for p in pids)
        texts = {str(p) for p in pids}

        def want(line: str) -> bool:
            if "alive" in line or not exact:
                return True
            m = PID_RE.search(line)
            return m is None or m.group(1) in texts

        for r in read(want):
            pt = point(r)
            if pt and pt[0] in long_keys:
                long.setdefault(pt[0], []).append(pt[1])
    queue: "collections.deque[list]" = collections.deque()  # [key or None, points or entry, last t, done]
    open_: Dict[Tuple[object, int], list] = {}
    newest = float("-inf")

    def ready(item: list) -> bool:
        return item[3] or item[2] < newest - SETTLE_S

    def out(item: list) -> Optional[dict]:
        if item[3]:
            return item[1]
        del open_[item[0]]
        return entry_of(item[1], lo, hi)

    for r in read(None):
        if seen is not None:
            seen(r)
        if r.get("kind", "exit") == "bazel":
            if lo <= (r.get("start") or 0) <= hi:
                queue.append([None, {"bazel": r}, 0, True])
        else:
            pt = point(r)
            if pt is None:
                continue
            key, p = pt
            if p["_t"] > newest:
                newest = p["_t"]
            if key in long:
                points = long.pop(key)
                queue.append([None, entry_of(points, lo, hi), 0, True])
            elif key in long_keys:
                continue  # summed at its first line
            elif key in open_:
                item = open_[key]
                item[1].append(p)
                item[2] = max(item[2], p["_t"])
            else:
                item = open_[key] = [key, [p], p["_t"], False]
                queue.append(item)
        while queue and ready(queue[0]):
            e = out(queue.popleft())
            if e is not None:
                yield e
    while queue:
        e = out(queue.popleft())
        if e is not None:
            yield e


def usage(records: Iterable[dict], lo: float, hi: float) -> List[dict]:
    """`stream_usage` over records in a list: the processes first, then the Bazel commands."""
    recs = list(records)
    got = list(stream_usage(lambda want: recs, lo, hi))
    return [e for e in got if "bazel" not in e] + [e for e in got if "bazel" in e]


def file_usage(path: Path, lo: float, hi: float, seen: Optional[Callable[[dict], None]] = None) -> Iterator[dict]:
    return stream_usage(lambda want: lines(path, want), lo, hi, seen)


class Sums:
    """`summarize` one entry at a time: what it keeps grows with the programs' names, not the processes."""

    def __init__(self) -> None:
        self.by: Dict[str, List[float]] = collections.defaultdict(lambda: [0, 0.0, 0.0, 0.0])
        self.delay: Dict[str, float] = collections.Counter()
        self.bz = {"commands": 0, "wall_s": 0.0, "critical_path_s": 0.0, "actions": collections.defaultdict(lambda: [0, 0.0])}
        self.processes, self.cpu_ns, self.wait_ns, self.pre = 0, 0, 0, 0

    def add(self, e: dict) -> None:
        if "bazel" in e:
            b, bz = e["bazel"], self.bz
            bz["commands"] += 1
            bz["wall_s"] += (b.get("wall_ms") or 0) / 1000
            bz["critical_path_s"] += (b.get("critical_path_ms") or 0) / 1000
            for m, a in (b.get("actions") or {}).items():
                x = bz["actions"][m]
                x[0] += a.get("n", 0); x[1] += a.get("ms", 0) / 1000
            return
        g = self.by[e["name"]]
        g[0] += 1; g[1] += e["cpu_ns"] / 1e9; g[2] += e["wait_ns"] / 1e9; g[3] += e["elapsed_ns"] / 1e9
        for k, v in e["delay"].items():
            self.delay[k] += v / 1e9
        self.processes += 1
        self.cpu_ns += e["cpu_ns"]
        self.wait_ns += e["wait_ns"]
        self.pre += 1 if e["pre"] else 0

    def result(self, top: int = 30) -> dict:
        bz = self.bz
        return {
            "processes": self.processes, "cpu_s": round(self.cpu_ns / 1e9, 1),
            "wait_s": round(self.wait_ns / 1e9, 1),
            "delay_s": {k: round(v, 1) for k, v in sorted(self.delay.items())},
            "pre": self.pre,
            "by_program": [[k, int(n), round(c, 1), round(w, 1), round(el, 1)]
                           for k, (n, c, w, el) in sorted(self.by.items(), key=lambda kv: -kv[1][1])[:top]],
            "bazel": {"commands": bz["commands"], "wall_s": round(bz["wall_s"], 1), "critical_path_s": round(bz["critical_path_s"], 1),
                      "actions": {m: [n, round(s, 1)] for m, (n, s) in sorted(bz["actions"].items(), key=lambda kv: -kv[1][1])[:top]}},
        }


def summarize(entries: Iterable[dict], top: int = 30) -> dict:
    s = Sums()
    for e in entries:
        s.add(e)
    return s.result(top)


# ---------------------------------------------------------------- run summaries and the ranking

def run_summaries(into: Path, runs: Path) -> int:
    written = 0
    for path in sorted(into.glob("*/org-eng-*.jsonl.gz")):
        name = path.name[:-len(".jsonl.gz")]
        run_id = name[len("org-eng-"):]
        rdir = runs / run_id
        out = rdir / "proctime.json"
        if not rdir.is_dir() or (out.exists() and out.stat().st_mtime >= path.stat().st_mtime):
            continue
        span: List[float] = []

        def seen(r: dict) -> None:
            t = r.get("end") or r.get("at") or r.get("start")
            if isinstance(t, (int, float)):
                if not span:
                    span[:] = [t, t]
                elif t < span[0]:
                    span[0] = t
                elif t > span[1]:
                    span[1] = t

        s = summarize(file_usage(path, 0, float("inf"), seen))
        if not span:
            continue
        s.update({"v": 1, "run": run_id, "node": path.parent.name, "from": round(span[0]), "to": round(span[1])})
        tmp = out.with_name(out.name + ".tmp")
        tmp.write_text(json.dumps(s, indent=1) + "\n")
        tmp.rename(out)
        written += 1
    return written


def hours(s: float) -> str:
    return "%.1f" % (s / 3600) if s >= 360 else "%.2f" % (s / 3600)


def ranking(into: Path, days: float, now: float) -> str:
    lo = now - days * 86400
    eng, host = Sums(), Sums()
    runs_by: Dict[str, set] = collections.defaultdict(set)
    nruns = set()
    for path in sorted(into.glob("*/*.jsonl*")):
        if path.name.endswith(".part"):
            continue
        try:
            if path.stat().st_mtime < lo:
                continue
        except OSError:
            continue
        name = path.name.split(".jsonl")[0]
        if name.startswith("host-"):
            for e in file_usage(path, lo, now):
                host.add(e)
        elif name.startswith("org-eng-") and not name.startswith("org-eng-kpi"):
            nruns.add(name)
            for e in file_usage(path, lo, now):
                if "name" in e:
                    runs_by[e["name"]].add(name)
                eng.add(e)
        else:
            continue  # neither summed nor counted: not read
    se, sh = eng.result(25), host.result(10)
    total = se["cpu_s"] or 1
    out = ["# Where the slots' CPU goes", "",
           "Written by `incus/proctime/collect.py` of `org-004/org` at %s, from the per-process records of every node:"
           % time.strftime("%Y-%m-%d %H:%M %Z", time.localtime(now)),
           "the last %g days, %d engineers' runs, %s CPU-hours in their containers (waiting for a core: %s hours)."
           % (days, len(nruns), hours(se["cpu_s"]), hours(se["wait_s"])), "",
           "## By program, engineers' containers", "",
           "| Program | CPU-h | Share | Processes | Runs | Waited for a core, h |", "|---|---:|---:|---:|---:|---:|"]
    for name, n, cpu, wait, _el in se["by_program"]:
        out.append("| `%s` | %s | %.1f%% | %d | %d | %s |" % (name.replace("|", "/"), hours(cpu), 100 * cpu / total, n,
                                                               len(runs_by.get(name, ())), hours(wait)))
    d = se["delay_s"]
    out += ["", "Held off the CPU by the kernel's delays (h): %s." % (", ".join("%s %s" % (k, hours(v)) for k, v in d.items()) or "none"),
            "", "## Bazel, engineers' containers", "",
            "%d commands, %s hours of wall, %s hours on their critical paths. Action time by mnemonic (actions overlap, so"
            " these add to more than the wall):" % (se["bazel"]["commands"], hours(se["bazel"]["wall_s"]),
                                                    hours(se["bazel"]["critical_path_s"])), "",
            "| Mnemonic | Actions | Action-h |", "|---|---:|---:|"]
    for m, (n, s) in list(se["bazel"]["actions"].items())[:15]:
        out.append("| %s | %d | %s |" % (m.replace("|", "/"), n, hours(s)))
    out += ["", "## org's own processes on the nodes", "", "%s CPU-hours." % hours(sh["cpu_s"]), "",
            "| Program | CPU-h | Processes |", "|---|---:|---:|"]
    for name, n, cpu, _w, _el in sh["by_program"]:
        out.append("| `%s` | %s | %d |" % (name.replace("|", "/"), hours(cpu), n))
    return "\n".join(out) + "\n"


def main(argv: List[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--into", required=True)
    ap.add_argument("--runs")
    ap.add_argument("--ranking")
    ap.add_argument("--local-name", default="local")
    ap.add_argument("--keep-days", type=float, default=30)
    ap.add_argument("--days", type=float, default=7)
    ap.add_argument("--no-pull", action="store_true")
    a = ap.parse_args(argv)
    into = Path(a.into).expanduser()
    into.mkdir(parents=True, exist_ok=True)
    os.chmod(str(into), 0o700)
    now = time.time()
    said = {"at": round(now)}
    if not a.no_pull:
        for node, prefix in remotes(a.local_name):
            n, err = pull(node, prefix, into)
            said[node] = err or n
    said["expired"] = expire(into, a.keep_days, now)
    if a.runs:
        said["summaries"] = run_summaries(into, Path(a.runs).expanduser())
    if a.ranking:
        dest = Path(a.ranking).expanduser()
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".tmp")
        tmp.write_text(ranking(into, a.days, now))
        tmp.rename(dest)
    print(json.dumps(said, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
