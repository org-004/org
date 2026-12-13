"""The ledger: everything the manager's side keeps on disk.

    $ORG_HOME/                 default ~/.org
      config.json               machines, budget calibration, model defaults
      projects.json             name -> repos
      desk/                     the only place the manager chat may write
        drafts/<spec-id>.md     specs under refinement
        directives/             the owner's: constraints.md, objectives.md, allocations.md
        programs/<program>/     each program's plan (program.md), its graph and its journal
        library/<topic>.md      what the organization knows; every engineer is given it
        projects/<name>.md      project briefs of an older ledger, still sent when present
        scratch/                throwaway clones and experiments
      specs/<spec-id>/          approved specs; written only by `org approve`
        spec.md                 read-only once approved
        meta.json               sha256, version, approval, parsed frontmatter
        spec.v<N>.md            earlier approved versions
      runs/<run-id>/            one engineer's attempt at one approved spec
        run.json                where it runs and what was last heard
        mirror/                 copy of the engineer's run directory, pulled by sync
      budget.json               weekly-limit samples and the calibrated dollars-per-percent
      graph.json                there once a spec with `after` was dispatched: this ledger has a plan
      alerts.jsonl              every pause, automatic retry and resume of a plan, one line each
      outbox.json               pauses on their way to notify.url, and those that could not be sent
      chat/                     the dashboard chatbot's session

The desk is separate from specs/ and runs/ so that one rule protects the record: the manager chat
is confined to the desk by Claude Code's sandbox and permission settings, and approved specs and
run records are only ever written by this program.
"""
from __future__ import annotations

from contextlib import contextmanager
import time
import fcntl
import copy
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from .util import read_json, write_json, write_text

DEFAULT_CONFIG: Dict[str, Any] = {
    "claude_bin": "claude",
    "engineer": {
        "model": "fable",
        "effort": "high",
        # A turn that ends without its structured output is resumed with a nudge this many times.
        "max_turn_retries": 3,
        # No stream event at all for this long means a hung process: kill it and resume.
        "silence_timeout_min": 90,
        # Held back from a spec's cost cap so a run that hits the cap can still write its report.
        "report_reserve_usd": 3.0,
        # A run that hit the weekly limit tries its turn again this often (minutes) rather than
        # sleeping to the reset time: a rejected request costs nothing, and an early reset of the
        # limit then lets the run go on. 0: sleep to the reset time as before.
        "limit_recheck_min": 30,
    },
    "manager": {
        "model": None,  # None: whatever the user's Claude Code settings say
        "effort": None,
        "ask_model": "sonnet",  # the dashboard's question box: status questions do not need the big model
        "ask_effort": "low",
        # The review between the specs of a plan (org/review.py). None: the manager chat's own.
        "review_model": None,
        "review_effort": None,
        "sandbox": True,
        "sandbox_exclude": [],  # more command patterns to run outside the sandbox, under permission rules
        "permission_mode": None,
        "network_allow": ["github.com", "*.github.com", "*.githubusercontent.com"],
        # True: the owner works with the chat directly. It may then change the organization's
        # repositories itself: no shell sandbox, so every shell command that is not a read asks;
        # pushes are no longer denied; and the chat is given the organization's GitHub token.
        "direct": False,
        # True, with `direct`: a chat may run `sudo` and `su`. Only for a machine that holds nothing
        # but the organization (a cloud VM): on the owner's own computer root is the wall between
        # the two. A turn of the loop never has it.
        "root": False,
        # The model and effort of a turn of the loop (org/loop.py). None: the manager's own.
        "turn_model": None,
        "turn_effort": None,
    },
    "machines": {
        # Where a spec runs when its header does not say: "incus", "ssh:<name>", "local", or a kind
        # a plugin provides. A manager that is itself a Docker container can only start containers.
        "default": "docker" if os.environ.get("ORG_IN_CONTAINER") else "incus",
        # Backends beyond the built-in ones (org/backends/). The Docker backend is one of these.
        "plugins": ["org.backends.docker"] if os.environ.get("ORG_IN_CONTAINER") else [],
        # The pool: Docker hosts and how many engineers each may run at once. A run that finds no
        # free slot waits in the queue. "host" is null for the daemon this side can reach
        # directly, or a DOCKER_HOST value such as ssh://user@bigbox.
        "docker": {
            "image": "org:latest",
            "network": "org-engineers",
            "prefix": "org-eng-",
            "push_token": True,
            "nodes": {"local": {"host": None, "slots": 4}},
        },
        # A fresh Incus container per run, copied from the template "base". Only containers whose
        # names start with "prefix" are ever touched. "slots" (null: no limit) is how many may run
        # at once.
        "incus": {"base": "org-base", "prefix": "org-eng-", "push_token": True, "slots": 4},
        # name -> {"host": "user@host", "options": ["-p", "2222"], "push_token": false}
        "ssh": {},
        # Runs on this machine with no isolation. For trying org out and for its tests.
        "local": {"enabled": False},
    },
    # The one GitHub owner whose repositories engineers can push to: the resource owner of the
    # token they are given. A spec that names a repository elsewhere is refused. None: no check.
    "github": {"owner": None},
    "budget": {
        # API-equivalent dollars per 1% of the weekly limit. None: learned from finished runs.
        "usd_per_weekly_pct": None,
        # A reading of the weekly limit lower than the one before it, inside one window, by more
        # than this many points is an early reset: the budget window starts again there (org/programs.py).
        "early_reset_min_points": 5,
    },
    "pricing": {},
    # How long `org status` waits for a machine before showing it as last seen.
    "status": {"sync_timeout_s": 8},
    # "view": the dashboard also shows web servers engineers are running, each under a hostname of
    # its own (org/view.py). Off unless turned on: such a page is untrusted content in your browser.
    # "enabled": false and `org up` stops the dashboard and leaves it stopped (incus/up.sh).
    "dash": {"port": 8787, "sync_interval_s": 10, "view": False, "enabled": True},
    # The pump (org/pumpd.py) as a service of this user. "enabled": false and `org up` stops it and
    # leaves it stopped: a machine that only holds boxes for someone to work in runs no organization.
    "pump": {"enabled": True},
    # Plans: specs joined by `after` (org/graph.py). Each number bounds what happens without the
    # person; past it the plan pauses and they are told.
    "graph": {
        "max_retries": 1,  # runs dispatched again on a review's `retry`, per version of a spec
        "max_resumes": 2,  # times a run whose runner died, or whose machine stopped, is resumed
        "dead_after_min": 5,  # how long a runner has been gone before it is resumed
        "review_timeout_min": 15,  # a review that has not answered by then is a pause
        "pause_above_weekly_pct": 80,  # nothing starts by itself at or above this share of the weekly limit
    },
    # The time cap enforced from the host (org/hostcap.py): a run past max_hours plus grace_min is
    # asked to stop, and one still not ended kill_after_min after that is ended by halting its machine.
    "host_cap": {"grace_min": 15, "kill_after_min": 5},
    # Where a pause is told to the person: an address that takes an HTTP POST of one line of
    # text, such as a push service's topic. None: pauses show in `org status` and the dashboard only.
    "notify": {"url": None, "headers": {}},
    # The manager's loop (org/loop.py): org wakes a headless session of the manager when a run
    # ended, something went wrong, or a time the manager named has come. Nothing runs by itself
    # until `enabled` is set. A turn is paid from its program's share of the budget window
    # (org/programs.py); that share, `turns_max_share`, `window_max_usd` and the brake
    # (graph.pause_above_weekly_pct) bound the loop.
    "loop": {
        "enabled": False,
        "gap_min": 5,  # minutes from the end of one turn to the start of the next, at least
        "settle_s": 120,  # how long a run's end must stand, over two ticks, before it wakes a turn
        "idle_wake_h": 6,  # with nothing running and no wake time named, look again after this
        "turn_max_usd": 10,  # a turn that has cost this much is killed
        "turn_timeout_min": 60,  # a turn that has run this long is killed (a clock that does not jump)
        # No turn of a program starts once its turns of this window have cost this share of its dollars.
        "turns_max_share": 0.4,
        # Where there are no programs, or their dollars are not known: no turn starts once the
        # turns of this window have cost this much.
        "window_max_usd": 150,
        "tells_per_day": 6,  # lines a turn's `tell` may send to the owner in a local day
        # The spend audit (org/audit.py): once a window, after its reset, a fresh session reports on
        # the window just closed; it may cost at most this many points of the weekly limit.
        "audit": True,
        "audit_max_pct": 1,
        # While the brake holds on a reading older than this many minutes, the loop takes a fresh one
        # itself (org/probe.py: a `claude -p` call on `probe_model`, a fraction of a cent), at most once
        # per interval, so that an early reset of the limit lifts the brake. 0: never.
        "probe_after_min": 30,
        "probe_model": "haiku",
    },
}

# What `org init` writes: only the knobs a person is likely to turn. Everything else comes from
# DEFAULT_CONFIG at load time, so new defaults reach existing ledgers.
STARTER_CONFIG = {
    "machines": {"ssh": {}},
    "budget": {"usd_per_weekly_pct": None},
}

GITIGNORE = "desk/scratch/\nruns/*/mirror/events.jsonl\nchat/\n*.tmp\n"

SPEC_ID_RE = re.compile(r"^(\d{3,})-([a-z0-9][a-z0-9-]*)$")
RUN_ID_RE = re.compile(r"^(\d{3,}-[a-z0-9][a-z0-9-]*)-r(\d+)$")


def deep_merge(base: dict, over: dict) -> dict:
    """`base` with `over` laid on it, key by key through nested dicts. The result shares nothing
    with either: a caller that changes what `Ledger.config()` returned must not change the
    defaults for every ledger of the process (a test did, and the next test read 0.02 for 15)."""
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


class Ledger:
    def __init__(self, root=None):
        chosen = root or os.environ.get("ORG_HOME") or (Path.home() / ".org")
        self.root = Path(chosen).expanduser().resolve()

    # ------------------------------------------------------------ paths
    @property
    def desk(self) -> Path:
        return self.root / "desk"

    @property
    def drafts(self) -> Path:
        return self.desk / "drafts"

    @property
    def scratch(self) -> Path:
        return self.desk / "scratch"

    @property
    def briefs(self) -> Path:
        return self.desk / "projects"

    @property
    def specs(self) -> Path:
        return self.root / "specs"

    @property
    def runs(self) -> Path:
        return self.root / "runs"

    @property
    def chat(self) -> Path:
        return self.root / "chat"

    @property
    def config_path(self) -> Path:
        return self.root / "config.json"

    @property
    def projects_path(self) -> Path:
        return self.root / "projects.json"

    @property
    def budget_path(self) -> Path:
        return self.root / "budget.json"

    def draft_path(self, spec_id: str) -> Path:
        return self.drafts / (spec_id + ".md")

    def spec_dir(self, spec_id: str) -> Path:
        return self.specs / spec_id

    def run_dir(self, run_id: str) -> Path:
        return self.runs / run_id

    def mirror_dir(self, run_id: str) -> Path:
        return self.runs / run_id / "mirror"

    # ------------------------------------------------------------ lifecycle
    def init(self) -> bool:
        """Create the layout. True when the ledger did not exist before."""
        fresh = not self.config_path.exists()
        for d in (self.drafts, self.scratch, self.briefs, self.specs, self.runs, self.chat):
            d.mkdir(parents=True, exist_ok=True)
        if fresh:
            write_json(self.config_path, STARTER_CONFIG)
        if not (self.root / ".gitignore").exists():
            write_text(self.root / ".gitignore", GITIGNORE)
        if not self.projects_path.exists():
            write_json(self.projects_path, {})
        return fresh

    def config(self) -> dict:
        cfg = deep_merge(DEFAULT_CONFIG, read_json(self.config_path, {}) or {})
        cfg["_home"] = str(self.root)  # for the parts that keep files beside the config
        return cfg

    def projects(self) -> dict:
        return read_json(self.projects_path, {}) or {}

    # ------------------------------------------------------------ specs
    def draft_ids(self) -> List[str]:
        return list(_derived(_listing(self.drafts, None), "sorted",
                             lambda names: sorted(n[:-3] for n in names if n.endswith(".md") and SPEC_ID_RE.match(n[:-3]))))

    def approved_ids(self) -> List[str]:
        return list(_derived(_listing(self.specs, "meta.json"), "sorted", sorted))

    def _spec_index(self) -> dict:
        """The sorted ids of every draft and approved spec, as a list, a set and by number; made
        again only when either listing is."""
        drafts, approved = _listing(self.drafts, None), _listing(self.specs, "meta.json")
        key = (str(self.root), "specs")
        hit = _DERIVED.get(key)
        if hit is not None and hit[0] is drafts and hit[1] is approved:
            return hit[2]
        ids = sorted(set(self.draft_ids()) | set(self.approved_ids()))
        by_number: Dict[int, List[str]] = {}
        for i in ids:
            by_number.setdefault(int(SPEC_ID_RE.match(i).group(1)), []).append(i)
        index = {"ids": ids, "set": frozenset(ids), "by_number": by_number}
        _DERIVED[key] = (drafts, approved, index)
        return index

    def spec_ids(self) -> List[str]:
        return list(self._spec_index()["ids"])

    def next_seq(self) -> int:
        seqs = [int(SPEC_ID_RE.match(i).group(1)) for i in self.spec_ids()]
        return (max(seqs) + 1) if seqs else 1

    def resolve_spec(self, ref: str) -> str:
        """Accept a full id, its number ("7", "007"), a unique prefix, or the path of its draft."""
        index = self._spec_index()
        ids = index["ids"]
        if "/" in ref or ref.endswith(".md"):
            ref = Path(ref).name[:-3] if ref.endswith(".md") else Path(ref).name
        if ref in index["set"]:
            return ref
        if ref.isdigit():
            hits = list(index["by_number"].get(int(ref), []))
        else:
            hits = [i for i in ids if i.startswith(ref)]
        if len(hits) == 1:
            return hits[0]
        if not hits:
            raise LookupError("no spec matches %r (known: %s)" % (ref, ", ".join(ids) or "none"))
        raise LookupError("%r is ambiguous: %s" % (ref, ", ".join(hits)))

    # ------------------------------------------------------------ runs
    def run_ids(self) -> List[str]:
        return list(_derived(_listing(self.runs, "run.json"), "sorted", lambda names: sorted(names, key=_run_key)))

    def runs_for(self, spec_id: str) -> List[str]:
        def by_spec(names):
            out: Dict[str, List[str]] = {}
            for r in sorted(names, key=_run_key):
                m = RUN_ID_RE.match(r)
                if m:
                    out.setdefault(m.group(1), []).append(r)
            return out

        return list(_derived(_listing(self.runs, "run.json"), "by_spec", by_spec).get(spec_id, []))

    def next_run_id(self, spec_id: str) -> str:
        nums = [int(RUN_ID_RE.match(r).group(2)) for r in self.runs_for(spec_id)]
        return "%s-r%d" % (spec_id, (max(nums) + 1) if nums else 1)

    def resolve_run(self, ref: str) -> str:
        """Accept a run id, a unique prefix of one, or a spec reference (meaning its latest run)."""
        ids = self.run_ids()
        if ref in ids:
            return ref
        hits = [r for r in ids if r.startswith(ref)]
        if len(hits) == 1:
            return hits[0]
        try:
            spec_id = self.resolve_spec(ref)
        except LookupError:
            spec_id = None
        if spec_id:
            of_spec = self.runs_for(spec_id)
            if of_spec:
                return of_spec[-1]
            raise LookupError("spec %s has no runs yet" % spec_id)
        if not hits:
            raise LookupError("no run matches %r (known: %s)" % (ref, ", ".join(ids) or "none"))
        raise LookupError("%r is ambiguous: %s" % (ref, ", ".join(hits)))

    @contextmanager
    def run_lock(self, run_id: str, wait: float = 0.0):
        """The run's own lock, the one sync holds while it pulls: yields True when it is held here.

        Whoever syncs a run, measures its container, deletes its machine or resumes it holds this
        while it reads the record and writes it, so that none of them writes over another. It is
        asked for without waiting unless `wait` says for how many seconds to keep asking; False
        means another process has it, and the caller leaves the run alone.
        """
        self.run_dir(run_id).mkdir(parents=True, exist_ok=True)
        with open(self.run_dir(run_id) / ".sync.lock", "w") as lock:
            end = time.time() + max(0.0, wait)
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.time() >= end:
                        yield False
                        return
                    time.sleep(0.05)
            yield True

    def run(self, run_id: str) -> dict:
        return read_json(self.run_dir(run_id) / "run.json", {}) or {}

    def save_run(self, run_id: str, record: dict) -> None:
        write_json(self.run_dir(run_id) / "run.json", record)

    def spec_meta(self, spec_id: str) -> Optional[dict]:
        return read_json(self.spec_dir(spec_id) / "meta.json")


def _run_key(rid: str):
    m = RUN_ID_RE.match(rid)
    return (m.group(1), int(m.group(2))) if m else (rid, 0)


# ---------------------------------------------------------------- listings, read again only when they change
#
# The pump asks for `run_ids`, `runs_for`, `approved_ids` and `spec_ids` hundreds of times a pass
# (a spec's current run, each `after` resolved, the board, the store), and each used to list the
# directory and stat a file in each of its ~500 entries: on org-main that was most of half a core
# (run 456). A listing is now kept, per directory, with the directory's mtime, and used again while
#   - the directory's mtime is the same (an entry made, removed or renamed in it changes it), and
#     it was more than RACY_S older than the moment the listing began (a change within the clock's
#     granularity of the listing itself would leave the mtime as it was: such a listing is not kept);
#   - and none of the entries that lacked their marker file (a run directory that has no run.json
#     yet, a spec directory without meta.json) has it now: those are looked at on every call,
#     because a file made inside an entry changes the entry's mtime, not the directory's.
# org never removes a run.json or a meta.json alone (only whole directories go), so a marker that
# was there stays there. The listing is shared by every Ledger of the process (by directory).
RACY_S = 2.0
_LISTINGS: Dict[tuple, dict] = {}
_DERIVED: Dict[tuple, tuple] = {}


def _listing(directory: Path, marker: Optional[str]) -> dict:
    """{"names": frozenset of the entries of `directory` (those holding `marker`, when one is
    given), "derived": {}} - the same object for as long as the listing holds."""
    key = (str(directory), marker)
    try:
        st = os.stat(directory)
    except OSError:
        _LISTINGS.pop(key, None)
        return {"names": frozenset(), "derived": {}}
    hit = _LISTINGS.get(key)
    if (hit is not None and hit["mtime_ns"] == st.st_mtime_ns and hit["ino"] == st.st_ino
            and not any(os.path.exists(os.path.join(key[0], n, marker)) for n in hit["pending"])):
        return hit
    began = time.time()
    names, pending = [], []
    try:
        with os.scandir(directory) as entries:
            for e in entries:
                if marker is None or os.path.exists(os.path.join(e.path, marker)):
                    names.append(e.name)
                else:
                    pending.append(e.name)
    except OSError:
        _LISTINGS.pop(key, None)
        return {"names": frozenset(), "derived": {}}
    entry = {"names": frozenset(names), "pending": tuple(pending), "mtime_ns": st.st_mtime_ns, "ino": st.st_ino, "derived": {}}
    if st.st_mtime < began - RACY_S:
        _LISTINGS[key] = entry
    else:
        _LISTINGS.pop(key, None)
    return entry


def _derived(entry: dict, name: str, make):
    """`make(names)`, kept on the listing so that it is made once per listing."""
    if name not in entry["derived"]:
        entry["derived"][name] = make(entry["names"])
    return entry["derived"][name]
