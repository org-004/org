"""The durable store: what the ledger knows, copied to a Postgres database that outlives the machine.

The ledger is files on one machine. The owner wants its telemetry kept somewhere that survives
that machine and can be read by a dashboard: a Postgres database (a free Supabase project). This
module copies rows there; it never reads from it, and nothing in org depends on it being there.

  where     `supabase.env` beside the two tokens (org/secrets.py: $ORG_SECRETS_DIR, else
            /run/org, in memory and readable by this user alone), or the file `store.env_file`
            of config.json names: KEY=VALUE lines, of which SUPABASE_DB_URL is used
            (postgresql://user:password@host:port/database). No file: the store is off, and
            nothing here does anything. The file beside the tokens is used only by the ledger
            in this user's home (~/.org): any other ledger must name its file. The password is never written to the ledger, a log or
            a command line: `psql` is given it in its environment.
  how       `psql`, because org is standard library only. One script per sync, in one
            transaction, on standard input.
  what      tables in `public`, each with row level security enabled and no policy, so that the
            project's public API keys can read and write nothing until a dashboard is given a
            policy of its own (the writer connects as the tables' owner):
              org_runs       one row a run: program, state, cost, forecast, times, result
              org_tasks      one row a task (a spec that names a program): status, needs, cost
              org_turns      one row a turn of the manager's loop
              org_sessions   one row a line of manager.jsonl: turns, reviews, questions, chats
              org_programs   one row a program and budget window: share against use, measure, its
                             venture (allocations.md, "" for none) and the repositories its tasks name
              org_samples    one row a measurement of a run's machine (about one a minute)
              org_calls      one row a model request of a run: its model and what it read
                             (input and cache tokens; output is known for a run, not a request)
              org_heartbeat  one row a machine: when it last wrote, which release, and `programs`,
                             the keys `org program` lists then (the page's tabs: a program removed from
                             the directives goes from the page within one pass, its rows staying)
              org_kpis       one row a program and KPI, from its project's newest kpi/kpis.json, and
                             platform's own three (org/kpi.py)
              org_kpi_points one row a project, KPI, series and commit measured (platform's: a UTC
                             day, its `commit` the day as YYYY-MM-DD); measuring a commit again
                             replaces its rows. A series a later measurement no longer prints is
                             not deleted, as no row here is.
  when      the pump service calls `sync_due` once a minute. Only rows whose content changed
            since they were last sent are sent (`<ledger>/store.json` keeps a hash of each).
            Samples and calls are read from files that only grow (a run's machine.jsonl and
            events.jsonl) from where the last copy ended, a bounded number of lines a pass;
            the heartbeat is sent at least every ten minutes, which also keeps a free project
            from being paused for a week without activity.

Transcripts are not rows. When the same file also holds SUPABASE_URL and the project's secret key
(read in `storage`, and nowhere else), the pump uploads each ended run's `events.jsonl` and
`runner.log`, gzip-compressed, to a private storage bucket (`org-transcripts`, made when it is
not there, never public) as `<machine>/<run>/<file>.gz`, with urllib. A file is uploaded again
only when its size or time changed since (`store.json` keeps both, and the object's path, which
org_runs carries as `transcript_path`). At most `UPLOADS_PER_PASS` files and `UPLOAD_PASS_S`
seconds a pass. One way, like the rows: nothing is read back or deleted. The key goes only into
two request headers; an error's text has it replaced.

Nothing here raises out of `sync_due`: a database or bucket that cannot be reached is logged
once, and the rows and files wait for the next pass.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote, unquote, urlsplit

from . import secrets
from .ledger import Ledger
from .util import now, read_json, write_json

ENV_NAME = "supabase.env"
EVERY_S = 60.0
HEARTBEAT_S = 600.0
PSQL_TIMEOUT_S = 90
SCHEMA_VERSION = 5
APPEND_LINES = 6000   # lines of machine.jsonl and events.jsonl read in one sync; what is left waits for the next
REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")  # owner/name, as kpi.REPO_RE
MANY = 400            # rows in one insert statement

# (table, key columns, other columns with their SQL types). Times are seconds since 1970 in the
# ledger and `timestamptz` here.
TABLES: Dict[str, Tuple[List[str], Dict[str, str]]] = {
    "org_runs": (["run_id"], {"run_id": "text", "spec_id": "text", "program": "text", "title": "text", "state": "text", "phase": "text",
                              "created_at": "timestamptz", "dispatched_at": "timestamptz", "finished_at": "timestamptz",
                              "cost_usd": "double precision", "cost_cap_usd": "double precision", "cost_by_model": "jsonb",
                              "expect_usd": "double precision", "expect_hours": "double precision", "elapsed_s": "double precision",
                              "model": "text", "node": "text", "machine": "jsonb", "result": "text", "detail": "text",
                              "transcript_path": "text", "transcript_at": "timestamptz"}),
    "org_tasks": (["spec_id"], {"spec_id": "text", "program": "text", "title": "text", "status": "text", "needs": "text[]",
                                "expect_usd": "double precision", "expect_hours": "double precision", "spent_usd": "double precision",
                                "hours": "double precision", "runs": "text[]", "result": "text"}),
    "org_turns": (["turn"], {"turn": "integer", "program": "text", "started_at": "timestamptz", "ended_at": "timestamptz", "why": "text",
                             "outcome": "text", "cost_usd": "double precision", "model": "text", "did": "text", "reason": "text"}),
    "org_sessions": (["id"], {"id": "text", "at": "timestamptz", "kind": "text", "program": "text", "model": "text",
                              "cost_usd": "double precision", "what": "text"}),
    "org_programs": (["window_start", "program"], {"window_start": "timestamptz", "program": "text", "window_end": "timestamptz",
                                                   "name": "text", "usd_share": "double precision", "slot_share": "double precision",
                                                   "share_usd": "double precision", "share_slot_hours": "double precision",
                                                   "spent_usd": "double precision", "committed_usd": "double precision",
                                                   "runs_usd": "double precision", "turns_usd": "double precision",
                                                   "slot_hours": "double precision", "running": "integer", "queued": "integer",
                                                   "held": "integer", "measure": "text", "venture": "text", "repos": "jsonb"}),
    "org_samples": (["run_id", "at"], {"run_id": "text", "at": "timestamptz", "cpu_s": "double precision", "memory_bytes": "bigint",
                                       "memory_peak_bytes": "bigint", "memory_limit_bytes": "bigint", "disk_bytes": "bigint",
                                       "processes": "integer", "oom_kill": "integer"}),
    "org_calls": (["run_id", "message_id"], {"run_id": "text", "message_id": "text", "at": "timestamptz", "model": "text", "session_id": "text",
                                             "subagent": "boolean", "input_tokens": "bigint",
                                             "cache_read_tokens": "bigint", "cache_write_tokens": "bigint", "cache_write_1h_tokens": "bigint"}),
    "org_heartbeat": (["machine"], {"machine": "text", "at": "timestamptz", "release": "text", "ledger": "text", "loop": "text",
                                       "programs": "jsonb"}),
    "org_kpis": (["program", "kpi"], {"program": "text", "kpi": "text", "ord": "integer", "tier": "text", "name": "text", "unit": "text",
                                      "better": "text", "description": "text", "series": "jsonb", "computed": "text", "project": "text",
                                      "repo": "text", "definition_commit": "text", "command": "jsonb", "paths": "jsonb",
                                      "timeout_s": "double precision"}),
    "org_kpi_points": (["project", "kpi", "series", "commit"], {"project": "text", "program": "text", "kpi": "text", "series": "text",
                                                                "commit": "text", "at": "timestamptz", "value": "double precision",
                                                                "run": "text", "note": "text", "definition_commit": "text",
                                                                "measured_at": "timestamptz"}),
}

_state = {"at": 0.0, "schema": False, "error": None, "upload_error": None}


# ---------------------------------------------------------------- where


def env_file(ledger: Ledger) -> Path:
    named = (ledger.config().get("store") or {}).get("env_file")
    return Path(str(named)) if named else secrets.directory() / ENV_NAME


def applies(ledger: Ledger) -> bool:
    """Whether this ledger is one the store is for: one whose config names the file, or the
    ledger in this user's home. A ledger anywhere else (a test's, a copy's, a probe's) on a
    machine that holds the address would otherwise write its rows among the real ones."""
    if (ledger.config().get("store") or {}).get("env_file"):
        return True
    try:
        return ledger.root.resolve() == (Path.home() / ".org").resolve()
    except OSError:
        return False


def read_env(path: Path) -> Dict[str, str]:
    """KEY=VALUE lines of a file, quotes around a value removed; {} when it cannot be read."""
    out: Dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.replace("export ", "").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        out[key] = value
    return out


def connection(ledger: Ledger) -> Optional[Dict[str, str]]:
    """The environment `psql` is given (PGHOST, PGPORT, PGUSER, PGPASSWORD, PGDATABASE,
    PGSSLMODE), from SUPABASE_DB_URL of the env file; None when the store is off."""
    if not applies(ledger):
        return None
    url = read_env(env_file(ledger)).get("SUPABASE_DB_URL") or ""
    if not url:
        return None
    parts = urlsplit(url)
    if parts.scheme not in ("postgres", "postgresql") or not parts.hostname:
        return None
    return {"PGHOST": parts.hostname, "PGPORT": str(parts.port or 5432), "PGUSER": unquote(parts.username or "postgres"),
            "PGPASSWORD": unquote(parts.password or ""), "PGDATABASE": unquote(parts.path.lstrip("/") or "postgres"),
            "PGSSLMODE": "require", "PGCONNECT_TIMEOUT": "15", "PGAPPNAME": "org-store"}


def problem(ledger: Ledger) -> Optional[str]:
    """Why the store cannot be written, or None when it is off or ready."""
    path = env_file(ledger)
    if not applies(ledger) or not path.exists():
        return None
    if not os.access(path, os.R_OK):
        return "%s is not readable by this user" % path
    if connection(ledger) is None:
        return "%s has no usable SUPABASE_DB_URL" % path
    if not shutil.which("psql"):
        return "psql is not installed (the postgresql-client package)"
    return None


def on(ledger: Ledger) -> bool:
    return connection(ledger) is not None and problem(ledger) is None


# ---------------------------------------------------------------- SQL


def lit(value, kind: str) -> str:
    """One value as a SQL literal of the column's type. Standard strings: a quote is doubled, and
    a backslash is itself."""
    if value is None:
        return "NULL"
    if kind == "timestamptz":
        return "to_timestamp(%r)" % float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else "NULL"
    if kind == "boolean":
        return "true" if value is True else ("false" if value is False else "NULL")
    if kind in ("double precision", "integer", "bigint"):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or value in (float("inf"), float("-inf")):
            return "NULL"
        return repr(float(value)) if kind == "double precision" else repr(int(value))
    if kind == "jsonb":
        return "%s::jsonb" % lit(json.dumps(value, sort_keys=True, default=str), "text")
    if kind == "text[]":
        items = value if isinstance(value, (list, tuple)) else [value]
        return "ARRAY[%s]::text[]" % ", ".join(lit(str(v), "text") for v in items)
    return "'%s'" % str(value).replace("\x00", "").replace("'", "''")


def schema_sql() -> str:
    """Make each table when it is not there, add a column a newer org knows and the table lacks,
    and enable row level security (with no policy: the public keys read and write nothing)."""
    out = []
    for table, (keys, cols) in TABLES.items():
        out.append("create table if not exists public.%s (%s, updated_at timestamptz not null default now(), primary key (%s));" % (
            table, ", ".join("%s %s" % (c, t) for c, t in cols.items()), ", ".join(keys)))
        for col, kind in cols.items():
            out.append("alter table public.%s add column if not exists %s %s;" % (table, col, kind))
        out.append("alter table public.%s enable row level security;" % table)
    return "\n".join(out) + "\n"


def upsert_sql(table: str, row: dict) -> str:
    keys, cols = TABLES[table]
    names = list(cols)
    return "insert into public.%s (%s, updated_at) values (%s, now()) on conflict (%s) do update set %s, updated_at = now();" % (
        table, ", ".join(names), ", ".join(lit(row.get(c), cols[c]) for c in names), ", ".join(keys),
        ", ".join("%s = excluded.%s" % (c, c) for c in names if c not in keys))


def upsert_many_sql(table: str, found: List[dict]) -> List[str]:
    """The same for many rows, `MANY` to a statement. No two rows of `found` may share a key."""
    keys, cols = TABLES[table]
    names = list(cols)
    out = []
    for i in range(0, len(found), MANY):
        values = ",\n".join("(%s, now())" % ", ".join(lit(row.get(c), cols[c]) for c in names) for row in found[i:i + MANY])
        out.append("insert into public.%s (%s, updated_at) values\n%s\non conflict (%s) do update set %s, updated_at = now();" % (
            table, ", ".join(names), values, ", ".join(keys), ", ".join("%s = excluded.%s" % (c, c) for c in names if c not in keys)))
    return out


# ---------------------------------------------------------------- rows



def _desk_repo(ledger) -> str:
    """The desk's own repository (owner/name, lower case), read from its git config, or "". It is private:
    the public page must not link it, though a program's tasks may name it."""
    try:
        text = (ledger.desk / ".git" / "config").read_text()
    except OSError:
        return ""
    m = re.search(r'\[remote "origin"\][^\[]*?url\s*=\s*(\S+)', text)
    if not m:
        return ""
    return re.sub(r"^.*github\.com[/:]|\.git$|/$", "", m.group(1)).lower()

def rows(ledger: Ledger, t: Optional[float] = None) -> Dict[str, List[dict]]:
    """Every row of every table as the ledger has it now (the heartbeat is made by `sync`)."""
    from . import board, kpi, loop, manager, programs, status

    t = now() if t is None else t
    out: Dict[str, List[dict]] = {name: [] for name in TABLES}
    kept = _uploaded(read_json(book_path(ledger), {}) or {})
    for run_id in ledger.run_ids():
        up = kept.get("%s/%s" % (run_id, FILES[0])) or {}
        rec = ledger.run(run_id)
        v = status.run_view(ledger, run_id, None)
        elapsed = v.get("elapsed_s")
        out["org_runs"].append({
            "run_id": run_id, "spec_id": v.get("spec_id"), "program": programs.of_run(ledger, rec) or None, "title": v.get("title"),
            "state": v.get("state"), "phase": v.get("phase"), "created_at": rec.get("created_at"), "dispatched_at": rec.get("dispatched_at"),
            "finished_at": v.get("finished_at"), "cost_usd": v.get("cost_usd"), "cost_cap_usd": v.get("cost_cap_usd"),
            "cost_by_model": v.get("cost_by_model") or None, "expect_usd": v.get("expect_usd"), "expect_hours": v.get("expect_hours"),
            # To the minute: a running run's row is then sent once a minute and not once a pass.
            "elapsed_s": (int(elapsed) // 60 * 60) if isinstance(elapsed, (int, float)) and not v.get("terminal") else elapsed,
            "model": v.get("model"), "node": (v.get("machine") or {}).get("node"), "machine": v.get("telemetry") or None,
            "result": (v.get("result") or {}).get("msg") if isinstance(v.get("result"), dict) else None, "detail": v.get("detail"),
            "transcript_path": up.get("path"), "transcript_at": up.get("at")})
    table = programs.load(ledger)
    repos: Dict[str, List[str]] = {}
    desk_repo = _desk_repo(ledger)
    for p in table["programs"]:
        named: Dict[str, int] = {}
        for task in board.tasks(ledger, p["key"]):
            for repo in task["repos"]:
                repo = re.sub(r"^https://github\.com/|\.git$|/$", "", repo.strip())
                if REPO_RE.fullmatch(repo) and repo.lower() != desk_repo:
                    named[repo] = named.get(repo, 0) + 1
            out["org_tasks"].append({"spec_id": task["id"], "program": p["key"], "title": task["title"], "status": task["status"],
                                     "needs": task["after"], "expect_usd": task["expect_usd"], "expect_hours": task["expect_hours"],
                                     "spent_usd": task["spent_usd"], "hours": task["hours"], "runs": task["runs"], "result": task["result"]})
        # The repositories the program's tasks work in, the most named first: the page links them by venture.
        repos[p["key"]] = sorted(named, key=lambda r: (-named[r], r))
    for line in loop.turns(ledger):
        answer = line.get("answer") if isinstance(line.get("answer"), dict) else {}
        out["org_turns"].append({"turn": line["turn"], "program": line.get("program"), "started_at": line.get("started_at"),
                                 "ended_at": line.get("ended_at"), "why": line.get("why"), "outcome": line.get("outcome"),
                                 "cost_usd": line.get("cost_usd"), "model": line.get("model"),
                                 "did": " ".join(str(d) for d in answer.get("did") or []) or None, "reason": line.get("reason")})
    for entry in manager.sessions(ledger):
        blob = json.dumps(entry, sort_keys=True, ensure_ascii=True)
        out["org_sessions"].append({"id": hashlib.sha256(blob.encode()).hexdigest()[:24], "at": entry.get("at"), "kind": entry.get("kind"),
                                    "program": entry.get("program"), "model": entry.get("model"), "cost_usd": entry.get("cost_usd"),
                                    "what": entry.get("what")})
    if table["programs"]:
        used = programs.usage(ledger, t)
        boards = [used]
        if used["window"].get("early_reset"):
            # The window an early reset closed keeps its real end: its rows, written while it was
            # open with the regular reset as their end, are written again as it was.
            boards.insert(0, programs.usage(ledger, win=programs.window_before(ledger, used["window"]["start"])))
        for used in boards:
            for p in used["programs"]:
                out["org_programs"].append({
                    "window_start": used["window"]["start"], "window_end": used["window"]["end"], "program": p["key"], "name": p["name"],
                    "usd_share": p["usd_share"], "slot_share": p["slot_share"], "share_usd": _round(p["share_usd"], 2),
                    "share_slot_hours": _round(p["share_slot_hours"], 2), "spent_usd": round(p["spent_usd"], 4), "committed_usd": round(p["committed_usd"], 4),
                    "runs_usd": round(p["runs_usd"], 4), "turns_usd": round(p["turns_usd"], 4), "slot_hours": round(p["slot_hours"], 2),
                    "running": p["running"], "queued": p["queued"], "held": p["held"], "measure": board.measure(ledger, p["key"]) or None,
                    "venture": p.get("venture") or None, "repos": repos.get(p["key"]) or None})
    out["org_kpis"], out["org_kpi_points"] = kpi.store_rows(ledger, _release())
    return out


def _lines_from(path: Path, offset: int, room: int) -> Tuple[List[bytes], int]:
    """Whole lines of a file that only grows, from a byte offset, at most `room` of them, and the
    offset after the last one taken. A file shorter than the offset was replaced: from its start."""
    out: List[bytes] = []
    try:
        size = path.stat().st_size
        if size < offset:
            offset = 0
        if size == offset or room <= 0:
            return out, offset
        with open(path, "rb") as f:
            f.seek(offset)
            while len(out) < room:
                raw = f.readline()
                if not raw.endswith(b"\n"):
                    break  # the end, or a line still being written
                offset += len(raw)
                out.append(raw)
    except OSError:
        pass
    return out, offset


def _objects(lines: List[bytes]):
    for raw in lines:
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        if isinstance(obj, dict):
            yield obj


def _stamp(text) -> Optional[float]:
    """An ISO 8601 time as seconds since 1970, or None."""
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def sample_rows(run_id: str, lines: List[bytes]) -> List[dict]:
    """Lines of a run's machine.jsonl (org/telemetry.py) as rows of org_samples, one a time."""
    out: Dict[float, dict] = {}
    for m in _objects(lines):
        at = m.get("at")
        if isinstance(at, (int, float)) and not isinstance(at, bool):
            out[float(at)] = {"run_id": run_id, "at": float(at), "cpu_s": m.get("cpu_s"), "memory_bytes": m.get("memory_bytes"),
                              "memory_peak_bytes": m.get("memory_peak_bytes"), "memory_limit_bytes": m.get("memory_limit_bytes"),
                              "disk_bytes": m.get("disk_bytes"), "processes": m.get("processes"), "oom_kill": m.get("oom_kill")}
    return list(out.values())


def call_rows(run_id: str, lines: List[bytes]) -> List[dict]:
    """Lines of a run's events.jsonl as rows of org_calls. A request appears once for each block
    of its answer, with the same message id: the last one stands. What it read is exact (input
    and cache tokens). What it wrote is not in the row: the stream gives a request's output
    tokens as they stood when its answer began (measured on run 021: 9,718 summed over the
    requests against 390,035 in the sessions' own totals), so a run's output and its cost are
    org_runs' `cost_usd` and `cost_by_model`, which come from those totals."""
    out: Dict[str, dict] = {}
    for e in _objects(lines):
        message = e.get("message") if e.get("type") == "assistant" else None
        usage = message.get("usage") if isinstance(message, dict) else None
        if not isinstance(usage, dict) or not isinstance(message.get("id"), str) or not message["id"]:
            continue
        made = usage.get("cache_creation") if isinstance(usage.get("cache_creation"), dict) else {}
        out[message["id"]] = {"run_id": run_id, "message_id": message["id"][:80], "at": _stamp(e.get("timestamp")), "model": message.get("model"),
                              "session_id": e.get("session_id"), "subagent": e.get("parent_tool_use_id") is not None,
                              "input_tokens": usage.get("input_tokens"),
                              "cache_read_tokens": usage.get("cache_read_input_tokens"),
                              "cache_write_tokens": usage.get("cache_creation_input_tokens"),
                              "cache_write_1h_tokens": made.get("ephemeral_1h_input_tokens")}
    return list(out.values())


def appended(ledger: Ledger, offsets: Dict[str, int], room: int = APPEND_LINES) -> Tuple[List[str], Dict[str, int], Dict[str, int]]:
    """What the runs' growing files hold past `offsets` ({"<run>/<file>": bytes}), oldest run first,
    at most `room` lines in all: (statements, the offsets once they are sent, {table: rows})."""
    script: List[str] = []
    moved: Dict[str, int] = {}
    counts: Dict[str, int] = {}
    for run_id in ledger.run_ids():
        for name, path, table, make in (("machine.jsonl", ledger.run_dir(run_id) / "machine.jsonl", "org_samples", sample_rows),
                                        ("events.jsonl", ledger.mirror_dir(run_id) / "events.jsonl", "org_calls", call_rows)):
            if room <= 0:
                return script, moved, counts
            key = "%s/%s" % (run_id, name)
            before = int(offsets.get(key) or 0)
            lines, after = _lines_from(path, before, room)
            if after == before:
                continue
            room -= len(lines)
            moved[key] = after
            found = make(run_id, lines)
            if found:
                script.extend(upsert_many_sql(table, found))
                counts[table] = counts.get(table, 0) + len(found)
    return script, moved, counts


def _round(value, places: int):
    return round(value, places) if isinstance(value, (int, float)) and not isinstance(value, bool) else value


def _key(table: str, row: dict) -> str:
    return table + ":" + "|".join(str(row.get(k)) for k in TABLES[table][0])


def _digest(row: dict) -> str:
    return hashlib.sha256(json.dumps(row, sort_keys=True, default=str).encode()).hexdigest()[:16]


def book_path(ledger: Ledger) -> Path:
    return ledger.root / "store.json"


# ---------------------------------------------------------------- sending


class StoreError(Exception):
    pass


def psql(ledger: Ledger, script: str) -> None:
    """Run one script in one transaction. Raises StoreError with psql's last words when it fails;
    the password is in the child's environment, never among its arguments."""
    conn = connection(ledger)
    if conn is None:
        raise StoreError("the store is off")
    env = dict(os.environ, **conn)
    try:
        done = subprocess.run(["psql", "--no-psqlrc", "-q", "-v", "ON_ERROR_STOP=1", "--single-transaction", "-f", "-"],
                              input=script.encode("utf-8"), stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=PSQL_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise StoreError("psql could not run: %s" % type(e).__name__)
    if done.returncode != 0:
        words = done.stderr.decode("utf-8", "replace").strip().splitlines()
        raise StoreError(_clean(words[-1] if words else "psql exited with %d" % done.returncode, conn))


def _clean(text: str, conn: Dict[str, str]) -> str:
    """An error's text with the password taken out, should a driver ever echo it."""
    secret = conn.get("PGPASSWORD") or ""
    return (text.replace(secret, "***") if secret else text)[:300]


def sync(ledger: Ledger, t: Optional[float] = None) -> dict:
    """Send every row that changed since it was last sent, and the heartbeat when it is due.
    Returns {"sent": {table: n}, "heartbeat": bool}. Raises StoreError when the database refuses."""
    from . import programs

    t = now() if t is None else t
    book = read_json(book_path(ledger), {}) or {}
    sent_before = book.get("rows") if isinstance(book.get("rows"), dict) else {}
    script, marks, counts = [], {}, {}
    if book.get("schema") != SCHEMA_VERSION or not _state["schema"]:
        script.append(schema_sql())
    for table, found in rows(ledger, t).items():
        for row in found:
            key, digest = _key(table, row), _digest(row)
            if sent_before.get(key) == digest:
                continue
            script.append(upsert_sql(table, row))
            marks[key] = digest
            counts[table] = counts.get(table, 0) + 1
    offsets = book.get("offsets") if isinstance(book.get("offsets"), dict) else {}
    more, moved, grown = appended(ledger, offsets)
    script.extend(more)
    counts.update(grown)
    changed = bool(marks or moved)
    # The programs `org program` lists now ride on the heartbeat; one that was added or removed is sent
    # on this pass, not at the next ten-minute beat.
    current = programs.keys(ledger)
    beat = changed or current != book.get("programs") or t - float(book.get("heartbeat_at") or 0) >= HEARTBEAT_S
    if beat:
        script.append(upsert_sql("org_heartbeat", {"machine": socket.gethostname(), "at": t, "release": _release(), "ledger": str(ledger.root),
                                                  "loop": _loop_line(ledger), "programs": current}))
    if not script:
        return {"sent": {}, "heartbeat": False}
    psql(ledger, "\n".join(script) + "\n")
    _state["schema"] = True
    book.update(schema=SCHEMA_VERSION, rows=dict(sent_before, **marks), offsets=dict(offsets, **moved),
                heartbeat_at=t if beat else book.get("heartbeat_at"), programs=current if beat else book.get("programs"), last_ok_at=t, last_error=None)
    write_json(book_path(ledger), book)
    return {"sent": counts, "heartbeat": beat}


def _release() -> str:
    from . import __version__, admin

    return str(admin.current_release() or __version__)[:40]


def _loop_line(ledger: Ledger) -> str:
    try:
        from . import loop

        return str(loop.status(ledger).get("line") or "")[:200]
    except Exception:  # noqa: BLE001
        return ""


def sync_due(ledger: Ledger, log=lambda message: None, every: float = EVERY_S) -> Optional[dict]:
    """`sync` when the database is on, then `upload_due` when the bucket is, at most once every
    `every` seconds in this process. Never raises: a failure of either is logged when it starts and
    when it is over, and kept in store.json."""
    if _state["at"] and time.monotonic() - _state["at"] < every:
        return None
    _state["at"] = time.monotonic()
    got = _guarded(ledger, log, "error", "", "writing again", lambda: sync(ledger) if on(ledger) else None)
    _guarded(ledger, log, "upload_error", "transcripts: ", "transcripts: uploading again", lambda: upload_due(ledger))
    return got


def _guarded(ledger: Ledger, log, slot: str, prefix: str, again: str, work):
    """`work()`, with whatever it raises logged once (`slot` of `_state` and `last_<slot>` of store.json)."""
    try:
        got = work()
        if got is not None and _state[slot]:
            log("store: " + again)
            _state[slot] = None
        return got
    except Exception as e:  # noqa: BLE001  whatever it is, the rows and files wait for the next pass
        words = "%s: %s" % (type(e).__name__, e)
        if _state[slot] != words:
            log("store: %s%s" % (prefix, words))
            _state[slot] = words
        try:
            book = read_json(book_path(ledger), {}) or {}
            book.update({"last_" + slot: words, "last_" + slot + "_at": now()})
            write_json(book_path(ledger), book)
        except Exception:  # noqa: BLE001
            pass
        return None


# ---------------------------------------------------------------- transcripts

BUCKET = "org-transcripts"
FILES = ("events.jsonl", "runner.log")  # of a run's mirror: the transcript, and the last 5 MB of the runner's log
UPLOADS_PER_PASS = 4    # files uploaded in one pass at most
UPLOAD_PASS_S = 20.0    # no request starts after this many seconds of a pass, and none is given longer than what is left
HTTP_TIMEOUT_S = 20.0   # one request's timeout at most


def storage(ledger: Ledger) -> Optional[Tuple[str, str]]:
    """(the project's URL, its secret key) from the env file, or None: no upload is attempted.
    Plain http only to this machine (a test's stand-in), so that the key never crosses a network unencrypted."""
    if not applies(ledger):
        return None
    env = read_env(env_file(ledger))
    url, key = (env.get("SUPABASE_URL") or "").rstrip("/"), env.get("SUPABASE_SECRET_KEY") or ""
    host = urlsplit(url).hostname or ""
    if not key or not (url.startswith("https://") and host or url.startswith("http://") and host in ("127.0.0.1", "localhost")):
        return None
    return url, key


def bucket(ledger: Ledger) -> str:
    return str((ledger.config().get("store") or {}).get("bucket") or BUCKET)


def object_name(run_id: str, name: str, machine: Optional[str] = None) -> str:
    """Where a run's file goes in the bucket: `<machine>/<run>/<file>.gz`."""
    seg = lambda text: re.sub(r"[^A-Za-z0-9._-]+", "_", str(text)).strip(".") or "_"  # noqa: E731
    return "%s/%s/%s.gz" % (seg(machine or socket.gethostname()), seg(run_id), name)


def _uploaded(book: dict) -> Dict[str, dict]:
    return book.get("transcripts") if isinstance(book.get("transcripts"), dict) else {}


def _ended(ledger: Ledger, run_id: str) -> bool:
    from .runner import TERMINAL_STATES

    st = read_json(ledger.mirror_dir(run_id) / "status.json") or {}
    return ledger.run(run_id).get("state") in TERMINAL_STATES or (isinstance(st, dict) and st.get("state") in TERMINAL_STATES)


def waiting(ledger: Ledger) -> Tuple[List[Tuple[str, str, Path, dict]], int]:
    """The files of ended runs not uploaded as they are now, oldest run first: [(run, file, path,
    {"size", "mtime"})]; and how many transcripts are uploaded as they are."""
    kept = _uploaded(read_json(book_path(ledger), {}) or {})
    out, done = [], 0
    for run_id in ledger.run_ids():
        if not _ended(ledger, run_id):
            continue
        for name in FILES:
            try:
                s = (ledger.mirror_dir(run_id) / name).stat()
            except OSError:
                continue
            mark = {"size": s.st_size, "mtime": s.st_mtime}
            had = kept.get("%s/%s" % (run_id, name)) or {}
            if (had.get("size"), had.get("mtime")) == (mark["size"], mark["mtime"]):
                done += name == FILES[0]
            else:
                out.append((run_id, name, ledger.mirror_dir(run_id) / name, mark))
    return out, done


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # the key is not handed on to wherever a redirect points
        return None


def _call(where: Tuple[str, str], method: str, path: str, body: Optional[bytes], headers: Dict[str, str],
          timeout: float) -> Tuple[int, str]:
    """One request of the storage API: (status, the answer's text). A request that gets no answer
    raises StoreError, with the key taken out of its text."""
    base, key = where
    req = urllib.request.Request(base + "/storage/v1/" + path, data=body, method=method,
                                 headers=dict({"apikey": key, "Authorization": "Bearer " + key}, **headers))
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=timeout) as r:
            return r.status, r.read(65536).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        try:
            text = e.read(4000).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            text = ""
        return e.code, text
    except Exception as e:  # noqa: BLE001  URLError, a timeout, a reset connection
        raise StoreError(_hide("%s %s: %s" % (method, path, getattr(e, "reason", None) or e or type(e).__name__), key))


def _refused(where: Tuple[str, str], method: str, path: str, code: int, text: str) -> StoreError:
    try:
        said = json.loads(text)
        said = said.get("message") or said.get("error") or text if isinstance(said, dict) else text
    except ValueError:
        said = text
    return StoreError(_hide("%s %s: %d %s" % (method, path, code, " ".join(str(said).split())), where[1]))


def _hide(text: str, key: str) -> str:
    return _clean(text, {"PGPASSWORD": key})


def _make_bucket(where: Tuple[str, str], name: str, timeout) -> None:
    """The bucket as a private one: made when it is not there; one that is public is refused."""
    code, text = _call(where, "GET", "bucket/" + quote(name, safe=""), None, {}, timeout())
    if code == 200:
        try:
            public = json.loads(text).get("public")
        except (ValueError, AttributeError):
            public = None
        if public is not False:
            raise StoreError("the bucket %s is not private (public: %s): nothing is uploaded to it" % (name, public))
        return
    body = json.dumps({"id": name, "name": name, "public": False}).encode()
    code, text = _call(where, "POST", "bucket", body, {"Content-Type": "application/json"}, timeout())
    if code != 200:
        raise _refused(where, "POST", "bucket", code, text)


def upload_due(ledger: Ledger, t: Optional[float] = None, uploads: int = UPLOADS_PER_PASS, seconds: float = UPLOAD_PASS_S,
               clock=time.monotonic) -> Optional[dict]:
    """Upload the files of ended runs that changed since they were last uploaded, at most `uploads`
    of them and for at most `seconds`. Returns {"uploaded": n, "waiting": files left}, or None when
    there is no key. Raises StoreError at the first request refused; what was uploaded is kept."""
    where = storage(ledger)
    if where is None:
        return None
    t = now() if t is None else t
    end = clock() + seconds
    todo, _ = waiting(ledger)
    book = read_json(book_path(ledger), {}) or {}
    if not todo:
        if book.get("last_upload_error"):
            book.update(last_upload_error=None)
            write_json(book_path(ledger), book)
        return {"uploaded": 0, "waiting": 0}

    def timeout() -> float:
        left = end - clock()
        if left <= 0:
            raise StoreError("the pass's %g s are spent" % seconds)
        return min(HTTP_TIMEOUT_S, left)

    name = bucket(ledger)
    if book.get("bucket") != name:
        _make_bucket(where, name, timeout)
        book["bucket"] = name
        write_json(book_path(ledger), book)
    made = 0
    for run_id, file, path, mark in todo:
        if made >= uploads or clock() >= end:
            break
        try:
            body = gzip.compress(path.read_bytes())
        except OSError:
            continue
        obj = object_name(run_id, file)
        target = "object/%s/%s" % (quote(name, safe=""), quote(obj))
        limit = timeout()
        try:
            code, text = _call(where, "POST", target, body, {"Content-Type": "application/gzip", "x-upsert": "true",
                                                             "cache-control": "max-age=3600"}, limit)
        except StoreError:
            if made and limit < HTTP_TIMEOUT_S and clock() >= end:
                break  # cut short by the pass's bound after something went through: it waits for the next pass
            raise
        if code != 200:
            raise _refused(where, "POST", target, code, text)
        book["transcripts"] = dict(_uploaded(book), **{"%s/%s" % (run_id, file): dict(mark, path="%s/%s" % (name, obj), at=t)})
        book.update(last_upload_at=t, last_upload_error=None)
        write_json(book_path(ledger), book)
        made += 1
    return {"uploaded": made, "waiting": len(todo) - made}


def status(ledger: Ledger) -> dict:
    """{"on", "problem", "env_file", "last_ok_at", "last_error", "rows": how many are sent,
    "transcripts": {"on", "bucket", "uploaded", "waiting", "last_at", "last_error"}}"""
    book = read_json(book_path(ledger), {}) or {}
    todo, done = waiting(ledger)
    return {"on": on(ledger), "problem": problem(ledger), "env_file": str(env_file(ledger)), "last_ok_at": book.get("last_ok_at"),
            "last_error": book.get("last_error"), "rows": len(book.get("rows") or {}),
            "transcripts": {"on": storage(ledger) is not None, "bucket": bucket(ledger), "uploaded": done,
                            "waiting": len([1 for _, name, _, _ in todo if name == FILES[0]]),
                            "last_at": book.get("last_upload_at"), "last_error": book.get("last_upload_error")}}
