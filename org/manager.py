"""The manager: Claude Code with a persona, confined to its desk.

Two ways in, one persona:

  talk   an interactive session for refining specs. It can read everything and run anything, and
         it can write only inside the desk. Three layers hold that line, each for what it can see:
           - the Bash sandbox (Seatbelt on macOS, bubblewrap on Linux) confines shell commands to
             the working directory, which is the desk
           - permissions.blockWritesOutsideWorkingDirectories confines the file tools to it
           - deny rules refuse the commands that change remote state (push, pull requests, ...)
         `org` itself is excluded from the sandbox, because it must write the ledger and reach
         the machines, and goes through permission rules instead: its read commands are allowed,
         and the ones that are a human's decision (approve, dispatch, stop) always ask. That
         prompt is the approval step: the model can propose it, only the person can accept it.

  ask    one headless, read-only answer about the current state, for the dashboard's chat box and
         `org ask`. Nothing that would need permission can run at all.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from datetime import datetime
from pathlib import Path
from typing import Callable, List, Optional

from . import pricing, secrets, status
from .ledger import Ledger
from .sync import sync_all
from .util import fmt_stamp, now, read_json, read_text, render, write_json

PROMPTS = Path(__file__).parent / "prompts"
BIN = Path(__file__).resolve().parent.parent / "bin"

READ_COMMANDS = ["status", "peek", "logs", "plan", "report", "review", "sync", "spec ls", "spec show", "spec check", "task ls", "task show", "task check",
                 "machine ls", "project ls", "ls", "cat", "diff", "pool", "doctor", "config get", "node ls", "repos", "graph"]
# What a conversation may do by itself: drafts, the list of projects, a scratch copy of a repository.
DRAFT_COMMANDS = ["spec new", "spec revise", "task new", "task revise", "project add", "clone", "init"]
# Decisions that are the person's. `exec` is among them: it runs anything on an engineer's machine.
# So are the commands that change where engineers run or how many, and the installation itself.
# `drain`, `undrain` and `upgrade` decide when work runs and which code runs it.
HUMAN_COMMANDS = ["approve", "dispatch", "stop", "resume", "machine rm", "exec", "pump", "login",
                  "config set", "project rm", "node add", "node rm", "up", "down", "drain", "undrain", "upgrade", "view",
                  # `release` starts a held run of a plan whatever it waited for. `notify` sends a
                  # message out, and `review-run` is the review's own process, which only org starts.
                  "release", "notify", "review-run"]

# Commands that change state outside this machine. Bash deny rules match the form a model
# normally writes; they are a guard against an overeager manager, not a wall against a hostile
# one. The sandbox and the persona carry the rest.
OUTWARD = [
    "git push", "gh pr create", "gh pr merge", "gh pr close", "gh pr edit", "gh pr comment", "gh pr review", "gh pr reopen",
    "gh issue create", "gh issue close", "gh issue edit", "gh issue comment", "gh issue delete",
    "gh repo create", "gh repo delete", "gh repo edit", "gh repo rename", "gh repo archive", "gh repo fork",
    "gh release", "gh workflow run", "gh run rerun", "gh run cancel", "gh secret", "gh variable", "gh gist create",
]
# The same push, written with options before the verb (git -C <dir> push, git -c k=v push).
OUTWARD_FORMS = ["git * push *", "git * push"]
OUTWARD_API = ["gh api * -X *", "gh api * --method *", "gh api -X *", "gh api --method *", "gh api * -f *", "gh api * -F *",
               "gh api * --field *", "gh api * --raw-field *", "gh api * --input *"]


# Reading is the manager's job, anywhere on the machine. Inside the sandbox every shell command is
# allowed automatically and the operating system stops the writes; where the sandbox is off or not
# available, the harness allows read-only commands only inside the working directory, and a
# manager that has to ask before every `ls` of a checkout is no use. These are the read-only forms.
READ_SHELL = ["cd", "ls", "cat", "head", "tail", "wc", "stat", "file", "du", "tree", "rg", "grep", "find", "jq", "which", "pwd", "date"]
GIT_READ = ["status", "log", "show", "diff", "blame", "ls-files", "ls-remote", "rev-parse", "describe", "shortlog", "grep",
            "branch --list", "branch -a", "branch -r", "branch -vv", "remote -v", "remote show", "remote get-url", "worktree list"]
# What stands between the chat and the machine that holds it. The chat has no use for either:
# engineers' containers are reached with `org ls`, `org cat` and `org exec`.
HOST_COMMANDS = ["incus", "sudo", "su", "docker"]
# What is kept of those when the owner has set `manager.direct`: on a machine that runs on the
# owner's own computer, root owns the files that keep the two apart, so root stays out of reach.
# Incus and Docker then divide the machine for the manager; they are not a wall. On a machine
# that is the organization's alone (a cloud VM) the owner may give a chat root as well, with
# `manager.root` (`rooted`); a turn of the loop never has it (`turn_settings`).
ROOT_COMMANDS = ["sudo", "su"]
# How git finds the organization's token in a direct session: a credential helper for
# github.com alone, given through the session's environment and written to no file.
GIT_HELPER = '!f() { echo username=x-access-token; echo "password=$GH_TOKEN"; }; f'


def secret_paths() -> list:
    """Where logins live on this side, as permission-rule path patterns."""
    return secrets.rule_patterns()


def _org(commands) -> list:
    # With arguments and without: `org drain` and `org drain --wait` are the same decision.
    return [rule % c for c in commands for rule in ("Bash(org %s)", "Bash(org %s *)")]


def _read_rules() -> list:
    # No `git -C <dir> <verb>` forms: a wildcard before the verb would also admit options such as
    # `-c`, which can make git run a program. `cd <dir>` and then the plain form does the same job.
    return ["Bash(%s *)" % c for c in READ_SHELL] + ["Bash(git %s *)" % c for c in GIT_READ]


def sandbox_usable() -> bool:
    """Can Claude Code's shell sandbox actually start here?

    macOS has Seatbelt built in. Linux needs bubblewrap and socat, and bubblewrap must be allowed
    to make its namespaces, which a container only permits with the options `org up` gives the
    manager. A probe, because finding out mid-session leaves the shell unusable.
    """
    if sys.platform == "darwin":
        return shutil.which("sandbox-exec") is not None
    if not (shutil.which("bwrap") and shutil.which("socat")):
        return False
    try:
        return subprocess.run(["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--unshare-pid", "--proc", "/proc", "true"],
                              capture_output=True, timeout=15).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def direct(ledger: Ledger) -> bool:
    """Whether the owner has set `manager.direct`: the chat may then change the organization's
    repositories itself. It runs without the shell sandbox, so every shell command that is not
    a read asks the person; pushes and the other outward commands are no longer denied; and
    the session is given the organization's GitHub token. Off unless the owner turns it on."""
    return bool((ledger.config().get("manager") or {}).get("direct"))


def unasked(ledger: Ledger) -> bool:
    """Whether a direct chat runs without questions, as an engineer's session does: the owner
    has set `manager.direct` and `manager.permission_mode` to `bypassPermissions`. The machine
    is then the only wall, which is the owner's decision to make and nobody else's."""
    return direct(ledger) and (ledger.config().get("manager") or {}).get("permission_mode") == "bypassPermissions"


def rooted(ledger: Ledger) -> bool:
    """Whether a direct chat may run `sudo` and `su`: the owner has set `manager.direct` and
    `manager.root`, the literal `true`. For a machine that holds nothing but the organization:
    where it shares a computer with the owner, root is what keeps the two apart. A chat only:
    a turn, a question and a review keep the rules whatever this says."""
    return direct(ledger) and (ledger.config().get("manager") or {}).get("root") is True


def root_programs(ledger: Ledger) -> List[str]:
    """`manager.root_programs`: the programs whose loop turns and engineers have root on the nodes as a
    rooted chat does. The owner's to set (a turn may not set `manager`); nothing without `rooted`."""
    value = (ledger.config().get("manager") or {}).get("root_programs")
    return [p for p in value if isinstance(p, str) and p] if isinstance(value, list) else []


def program_rooted(ledger: Ledger, program: Optional[str]) -> bool:
    """Whether a turn of this program, or an engineer of its runs, has root on the nodes: the owner has
    rooted the chat (`manager.root`, so the machines are the organization's alone) and listed it."""
    return bool(program) and rooted(ledger) and program in root_programs(ledger)


def sandboxed(ledger: Ledger) -> bool:
    if direct(ledger):
        return False  # a sandboxed shell has no login and cannot write a clone outside the desk
    return bool((ledger.config().get("manager") or {}).get("sandbox", True)) and sandbox_usable()


def session_mode(ledger: Ledger, with_sandbox: Optional[bool] = None) -> Optional[str]:
    """The permission mode a manager session is started in; None leaves Claude Code's default.

    With the sandbox, the operating system stops shell writes outside the desk, so any mode is
    safe, including `auto`, where a classifier answers most prompts. Without it, nothing but a
    prompt stands between the manager and a write to the person's checkouts, and that prompt must
    go to the person, not to a classifier: so the session asks first (`manual`).
    """
    configured = (ledger.config().get("manager") or {}).get("permission_mode")
    if configured:
        return configured
    if with_sandbox is None:
        with_sandbox = sandboxed(ledger)
    return None if with_sandbox else "manual"


def settings(ledger: Ledger, mode: str, with_sandbox: Optional[bool] = None) -> dict:
    """The Claude Code settings layered over the user's own for a manager session."""
    mgr = ledger.config().get("manager") or {}
    desk, root = str(ledger.desk), str(ledger.root)
    # `manager.direct` changes the chat only: a question from the dashboard or a review stays
    # read-only whatever it says.
    direct_mode = mode == "talk" and direct(ledger)
    if direct_mode:
        with_sandbox = False
    if with_sandbox is None:
        with_sandbox = mode == "talk" and sandboxed(ledger)
    free = direct_mode and unasked(ledger)
    outward = [] if direct_mode else ["Bash(%s *)" % c for c in OUTWARD] + ["Bash(%s)" % c for c in OUTWARD_FORMS + OUTWARD_API]
    host = ([] if rooted(ledger) else ROOT_COMMANDS) if direct_mode else HOST_COMMANDS
    perms = {
        # Read(//**) as well as Read: the harness checks the paths given to ls, cat and the like
        # against read rules by path, and a rule without a path does not satisfy that check.
        "allow": ["Read", "Read(//**)", "Grep", "Glob"] + _org(READ_COMMANDS) + _read_rules(),
        # An ask rule asks in every permission mode, so a chat that is to run without
        # questions has none.
        "ask": [] if free else _org(HUMAN_COMMANDS) + ["Bash(ssh *)"],
        # An absolute path in a rule is written with a second leading slash.
        "deny": outward
        + ["Edit(/%s/specs/**)" % root, "Edit(/%s/runs/**)" % root, "Edit(/%s/config.json)" % root]
        # The logins this side hands to engineers are not a confined chat's to read or repeat.
        # A direct chat already holds both tokens in its environment, and the owner gave it
        # the files too: "The logins on this machine are yours to read".
        + ([] if direct_mode else ["Read(/%s)" % p for p in secret_paths()])
        # No MCP server is configured here and none may be: a tool from one would be a way out
        # of this machine that no rule above describes.
        + ["mcp__*"]
        + ["Bash(%s *)" % c for c in host] + ["Bash(%s)" % c for c in host],
        # In a direct session a file written outside the desk asks the person instead.
        "blockWritesOutsideWorkingDirectories": not direct_mode,
    }
    # The manager's memory is the desk and nothing else: Claude Code's own memory would keep facts
    # on one machine, out of the desk's history and out of the next machine's reach.
    out = {"permissions": perms, "disableClaudeAiConnectors": True, "autoMemoryEnabled": False}
    if mode == "talk":
        perms["allow"] += _org(DRAFT_COMMANDS) + ["Edit(/%s/**)" % desk, "WebSearch", "WebFetch"]
        if with_sandbox:
            out["sandbox"] = {
                "enabled": True,
                # The session was started on the strength of the sandbox: without it, do not run.
                "failIfUnavailable": True,
                "autoAllowBashIfSandboxed": True,
                "allowUnsandboxedCommands": False,
                # Outside the sandbox, and so under the permission rules above instead: org itself,
                # which writes the ledger and reaches the engineers' containers. Nothing else:
                # the chat has no GitHub login to keep out of the sandbox, because every
                # repository it works with is public. manager.sandbox_exclude adds more.
                "excludedCommands": ["org", "org *"] + list(mgr.get("sandbox_exclude") or []),
                "network": {"allowedDomains": list(mgr.get("network_allow") or [])},
            }
            # The same files, kept from sandboxed shell commands by the operating system.
            # So is Incus's directory, which holds its sockets: whoever can write to one can enter
            # every engineer's container. The directory and not the sockets: this user cannot
            # list it, and the sandbox can cover a directory it can reach but not a file inside
            # one it cannot read, so naming the sockets stops the sandbox from starting at all.
            hidden = [q for q in secrets.all_paths() + ["/var/lib/incus"] if os.path.exists(q)]
            if hidden:
                out["sandbox"]["filesystem"] = {"denyRead": hidden}
    return out


def launch_env(ledger: Ledger, github: bool = False, actor: bool = False) -> dict:
    """The environment of a manager session. `github` gives it the organization's token (a direct
    chat and a turn); `actor` sets ORG_ACTOR=manager (a chat and a turn, never a question or a review)."""
    env = dict(os.environ)
    # A review or a question started from inside a turn's process tree must not inherit its actor.
    env.pop("ORG_ACTOR", None)
    if actor:
        env["ORG_ACTOR"] = ACTOR
    # ~/.local/bin is where Claude Code installs itself, and a service or a command passed in
    # from the host has only the PATH it was given.
    env["PATH"] = os.pathsep.join([str(BIN), str(Path.home() / ".local" / "bin"), env.get("PATH", "")])
    env["ORG_HOME"] = str(ledger.root)
    # The manager's session makes model requests with the token this installation was handed.
    # It is given the GitHub token only when `github` is set (a direct chat or a turn).
    token = secrets.claude_token()
    if token and not env.get("CLAUDE_CODE_OAUTH_TOKEN") and not env.get("ANTHROPIC_API_KEY"):
        env["CLAUDE_CODE_OAUTH_TOKEN"] = token
    for name in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN"):
        env.pop(name, None)
    # A session started from inside a direct chat inherits that chat's environment: take the
    # credential helper out again, so that only a session meant to have it has it, once.
    kept = [(env.get("GIT_CONFIG_KEY_%d" % i), env.get("GIT_CONFIG_VALUE_%d" % i)) for i in range(int(env.get("GIT_CONFIG_COUNT") or 0))]
    for name in [k for k in env if k.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))] + ["GIT_CONFIG_COUNT"]:
        env.pop(name, None)
    kept = [(k, v) for k, v in kept if k is not None and v is not None and v != GIT_HELPER]
    for i, (k, v) in enumerate(kept):
        env["GIT_CONFIG_KEY_%d" % i], env["GIT_CONFIG_VALUE_%d" % i] = k, v
    if kept:
        env["GIT_CONFIG_COUNT"] = str(len(kept))
    if github:
        # Only a direct chat (`manager.direct`) or a turn is started this way: it is given the token that
        # engineers are given, which reaches the repositories of one organization, and git is
        # told to use it for github.com.
        github_token = secrets.github_token()
        if github_token:
            env["GH_TOKEN"] = github_token
            n = int(env.get("GIT_CONFIG_COUNT") or 0)
            env["GIT_CONFIG_KEY_%d" % n] = "credential.https://github.com.helper"
            env["GIT_CONFIG_VALUE_%d" % n] = GIT_HELPER
            env["GIT_CONFIG_COUNT"] = str(n + 1)
    # No claude.ai connectors, whatever the account has attached. A token from `claude
    # setup-token` cannot fetch them anyway; this holds if a wider login ever lands here.
    env["ENABLE_CLAUDEAI_MCP_SERVERS"] = "false"
    return env


# ---------------------------------------------------------------- a turn of the loop (org/loop.py)

ACTOR = "manager"  # the value of ORG_ACTOR in every chat and turn of the manager, and nowhere else


def turn_problems(ledger: Ledger) -> list:
    """What of R1 of spec 016 is missing for the loop to start a turn, as sentences; [] when a turn
    may start. A turn runs as a direct chat that asks nothing runs, and under nothing else."""
    mgr = ledger.config().get("manager") or {}
    out = []
    if not mgr.get("direct"):
        out.append("manager.direct is not true")
    if mgr.get("permission_mode") != "bypassPermissions":
        out.append("manager.permission_mode is not bypassPermissions")
    return out


def turn_settings(ledger: Ledger, program: Optional[str] = None) -> dict:
    """The settings of a turn: exactly `settings(ledger, "talk")` plus the deny rules of
    `loop.TURN_DENY_SHELL`, `loop.TURN_DENY_ORG` and `loop.TURN_DENY_CONFIG`, each in every form a session
    could type it, and no edit of the loop's own files by the file tools. `sudo` and `su` are denied too,
    unless the turn's `program` is one the owner gave root (`program_rooted`).
    Only used when `turn_problems` is empty, which is the loop's check, so `settings` is not asked
    to pretend that the ledger is direct. A chat never has these rules."""
    from . import loop

    out = settings(ledger, "talk")
    extra = []
    # Root is a chat's (`manager.root`), and a turn's only for a program the owner listed in
    # `manager.root_programs` (12-09: platform, to read and look after the live nodes).
    for c in list(loop.TURN_DENY_SHELL) + ([] if program_rooted(ledger, program) else ROOT_COMMANDS):
        extra += ["Bash(%s)" % c, "Bash(%s *)" % c]
    heads = ["org", "python3 -m org", "python -m org", str(BIN / "org"), "~/.local/bin/org",
             str(Path.home() / ".local" / "bin" / "org")]
    # `--home` is the only option that may stand before the verb. A pattern with a bare `*` there
    # would also deny `org spec new "Fix the login page"` and `org exec 012 -- docker compose down`.
    for head in heads:
        for c in loop.TURN_DENY_ORG:
            forms = ["%s %s" % (head, c), "%s %s *" % (head, c),
                     "%s --home * %s" % (head, c), "%s --home * %s *" % (head, c),
                     "%s --home=* %s" % (head, c), "%s --home=* %s *" % (head, c)]
            extra += ["Bash(%s)" % f for f in forms]
        # The two numbers that bound a turn are not the turn's to set, nor is the section that holds either.
        for c in loop.TURN_DENY_CONFIG:
            extra += ["Bash(%s)" % f for f in ("%s %s" % (head, c), "%s --home * %s" % (head, c), "%s --home=* %s" % (head, c))]
    # An absolute path in a rule is written with a second leading slash.
    extra += ["Edit(/%s/loop/**)" % ledger.root]
    deny = list(out["permissions"]["deny"])
    out["permissions"]["deny"] = deny + [r for r in extra if r not in deny]
    return out


def turn_env(ledger: Ledger) -> dict:
    """The environment of a turn: `launch_env(ledger, github=True)` with `ORG_ACTOR=manager`."""
    return launch_env(ledger, github=True, actor=True)


def actor_refusal(ledger: Ledger, command: str, header: Optional[dict] = None) -> Optional[str]:
    """Why `org approve`, `org dispatch` or `org release` (`command`) is refused to the manager, or
    None. Only when `ORG_ACTOR` is `manager` in this process's environment (R12 of spec 016): at
    the brake, `graph.over_budget`'s reason; for `approve` and `dispatch`, a spec whose `header`
    lacks `expect_usd` or `expect_hours`. Without `ORG_ACTOR` always None: a person's command
    behaves as it always has."""
    if os.environ.get("ORG_ACTOR") != ACTOR:
        return None
    from . import graph

    brake = graph.over_budget(ledger)
    if brake:
        return "org %s is refused to the manager at the brake: %s" % (command, brake)
    if command in ("approve", "dispatch"):
        missing = [k for k in ("expect_usd", "expect_hours") if not isinstance((header or {}).get(k), (int, float))]
        if missing:
            return ("org %s is refused to the manager: the spec's header lacks %s, its forecast of the whole run"
                    % (command, " and ".join(missing)))
    return None


def sessions_path(ledger: Ledger) -> Path:
    return ledger.root / "manager.jsonl"


def record_session(ledger: Ledger, kind: str, model: Optional[str], cost_usd: float, what: str, at: Optional[float] = None,
                   program: Optional[str] = None) -> None:
    """Append one line to `<ledger>/manager.jsonl` for a headless session of the manager that ended
    (R15 of spec 016): {"at", "kind" (`turn`, `review`, `ask`, or `audit` for the spend audit, which
    is no manager's and no program's: org/audit.py), "model", "cost_usd", "what"}, and
    "program" when the session was one program's, whose share of the window it is charged to.
    Never raises: a line that cannot be written is not worth failing the session for."""
    entry = {"at": now() if at is None else at, "kind": kind, "model": model, "cost_usd": round(float(cost_usd or 0.0), 6),
             "what": str(what)[:300]}
    if program:
        entry["program"] = str(program)
    try:
        path = sessions_path(ledger)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=True) + "\n")
    except OSError:
        pass


def sessions(ledger: Ledger) -> list:
    """Every line of manager.jsonl, oldest first; a line that is not a JSON object is skipped."""
    out = []
    try:
        with open(sessions_path(ledger), encoding="utf-8") as f:
            for raw in f:
                try:
                    entry = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(entry, dict):
                    out.append(entry)
    except OSError:
        pass
    return out


def sessions_cost(ledger: Ledger, since: float) -> dict:
    """What the manager's sessions that ended at or after `since` cost, by kind: {"turn": $,
    "review": $, "ask": $, "chat": $, "total": the headless ones, which is all but the chats}.
    A chat's lines are what `record_chats` has taken from this machine's transcripts."""
    out = {"turn": 0.0, "review": 0.0, "ask": 0.0, "chat": 0.0}
    for entry in sessions(ledger):
        if (entry.get("at") or 0) >= since and isinstance(entry.get("cost_usd"), (int, float)):
            kind = entry.get("kind") if entry.get("kind") in out else "other"
            out[kind] = out.get(kind, 0.0) + float(entry["cost_usd"])
    out["total"] = sum(v for k, v in out.items() if k != "chat")
    return out


def chat_folder(ledger: Ledger, home: Optional[Path] = None) -> Path:
    """Where Claude Code keeps the transcripts of conversations held in the desk: the directory
    named after the desk's path with every character that is not a letter or a digit replaced by
    `-`. `home` is where `.claude` lives, given by a test."""
    return (home or Path.home()) / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(ledger.desk))


def _chat_messages(path: Path, prices: dict):
    """(session id, wall time, model, dollars) for each assistant message of one transcript of a
    chat, each message once. Nothing for the transcript of a headless session (`entrypoint`
    "sdk-cli": a turn, a review or a question, each recorded with its own cost when it ends)."""
    seen = set()
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return
    for raw in lines:
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        msg = entry.get("message") if isinstance(entry, dict) else None
        if not isinstance(msg, dict) or entry.get("type") != "assistant" or not isinstance(msg.get("usage"), dict):
            continue
        if entry.get("entrypoint") == "sdk-cli":
            return
        try:
            at = datetime.fromisoformat(str(entry.get("timestamp")).replace("Z", "+00:00")).timestamp()
        except ValueError:
            continue
        key = msg.get("id") or entry.get("uuid")
        if key in seen:
            continue  # a message written once for each block of its content is one message
        seen.add(key)
        # A subagent's or a fork's transcript lies under its conversation's own directory.
        session = entry.get("sessionId") or (path.parent.parent.name if path.parent.name == "subagents" else path.stem)
        yield str(session), at, msg.get("model"), pricing.usage_cost(msg.get("model"), msg["usage"], prices) or 0.0


def _chat_files(ledger: Ledger, home: Optional[Path] = None) -> list:
    folder = chat_folder(ledger, home)
    return sorted(folder.rglob("*.jsonl")) if folder.is_dir() else []


def chat_cost_estimate(ledger: Ledger, since: float, home: Optional[Path] = None) -> Optional[float]:
    """An estimate of what the manager's chats cost since `since` (R21 of spec 016): the token counts
    of Claude Code's own transcripts of conversations in the desk (`chat_folder`, subagents' and
    forks' included), messages at or after `since`, times `org/pricing.py`'s prices. None when
    there is no transcript to read. Labelled an estimate wherever it is shown."""
    files = _chat_files(ledger, home)
    if not files:
        return None
    prices = pricing.table(ledger.config().get("pricing"))
    return sum(cost for path in files for _, at, _, cost in _chat_messages(path, prices) if at >= since)


def chats_path(ledger: Ledger) -> Path:
    return ledger.root / "chats.json"


def chat_sessions(ledger: Ledger, home: Optional[Path] = None) -> dict:
    """Every chat held in the desk on this machine, from its transcripts:
    {session id: {"cost_usd", "first_at", "last_at", "messages", "model": the one most used}}.

    A transcript whose size and time of change are those of the last call is not read again: what
    it came to is kept in `<ledger>/chats.json` under "files". Costs are tokens times list prices,
    so they are estimates, and they are of this machine only: a chat held on another machine (the
    owner's laptop VM) is counted there."""
    book = read_json(chats_path(ledger), {}) or {}
    kept = book.get("files") if isinstance(book.get("files"), dict) else {}
    prices = pricing.table(ledger.config().get("pricing"))
    files, out = {}, {}
    for path in _chat_files(ledger, home):
        try:
            stat = path.stat()
        except OSError:
            continue
        had = kept.get(str(path))
        if isinstance(had, dict) and had.get("size") == stat.st_size and had.get("mtime") == stat.st_mtime:
            got = had
        else:
            got = {"size": stat.st_size, "mtime": stat.st_mtime, "sessions": {}}
            for session, at, model, cost in _chat_messages(path, prices):
                row = got["sessions"].setdefault(session, {"cost_usd": 0.0, "first_at": at, "last_at": at, "messages": 0, "models": {}})
                row["cost_usd"] += cost
                row["first_at"], row["last_at"] = min(row["first_at"], at), max(row["last_at"], at)
                row["messages"] += 1
                row["models"][str(model)] = row["models"].get(str(model), 0) + 1
        files[str(path)] = got
        for session, row in (got.get("sessions") or {}).items():
            total = out.setdefault(session, {"cost_usd": 0.0, "first_at": row["first_at"], "last_at": row["last_at"], "messages": 0, "models": {}})
            total["cost_usd"] += row["cost_usd"]
            total["first_at"], total["last_at"] = min(total["first_at"], row["first_at"]), max(total["last_at"], row["last_at"])
            total["messages"] += row["messages"]
            for model, n in (row.get("models") or {}).items():
                total["models"][model] = total["models"].get(model, 0) + n
    book["files"] = files
    try:
        write_json(chats_path(ledger), book)
    except OSError:
        pass
    for row in out.values():
        models = row.pop("models")
        row["model"] = max(models, key=models.get) if models else None
        row["cost_usd"] = round(row["cost_usd"], 6)
    return out


CHAT_MIN_USD = 0.01  # a chat is recorded again when it has cost this much more


def record_chats(ledger: Ledger, home: Optional[Path] = None) -> float:
    """Append a line of kind `chat` to manager.jsonl for every chat of this machine that has cost
    more since it was last recorded: {"at": its last message, "cost_usd": what it cost since,
    "what": "chat <id>: <n> messages"}. What has been recorded of each chat is kept in
    `<ledger>/chats.json` under "recorded". Returns the dollars recorded by this call; never raises."""
    try:
        sessions = chat_sessions(ledger, home)
        book = read_json(chats_path(ledger), {}) or {}
        recorded = book.get("recorded") if isinstance(book.get("recorded"), dict) else {}
        added = 0.0
        for session, row in sorted(sessions.items(), key=lambda kv: kv[1]["last_at"]):
            more = row["cost_usd"] - float(recorded.get(session) or 0.0)
            if more < CHAT_MIN_USD:
                continue
            record_session(ledger, "chat", row.get("model"), more, "chat %s: %d messages" % (session[:8], row["messages"]), at=row["last_at"])
            recorded[session] = row["cost_usd"]
            added += more
        if added:
            book["recorded"] = recorded
            write_json(chats_path(ledger), book)
        return round(added, 6)
    except Exception:  # noqa: BLE001  metering a chat must never stop what called it
        return 0.0


_chats_last = {"at": 0.0}
CHATS_EVERY_S = 300.0


def record_chats_due(ledger: Ledger, every: float = CHATS_EVERY_S) -> float:
    """`record_chats`, at most once every `every` seconds in this process: what the pump service calls."""
    import time as _time

    if _chats_last["at"] and _time.monotonic() - _chats_last["at"] < every:
        return 0.0
    _chats_last["at"] = _time.monotonic()
    return record_chats(ledger)


def machines_help(cfg: dict) -> str:
    """The sentence of the persona that says what a spec's `machine` may be, from what is configured here."""
    from . import backends

    machines = cfg.get("machines") or {}
    default = (machines.get("default") or "incus").split(":")[0]
    try:
        kinds = backends.kinds(cfg)
    except backends.BackendError:
        kinds = [default]
    known = {
        "incus": "`incus` (a fresh container for the run, copied from the template)",
        "docker": "`docker` (a fresh container; `docker:<node>` names a Docker host from `org pool`)",
    }
    parts = [known.get(default, "`%s`" % default) + ", the default"]
    parts += [known[k] for k in ("incus", "docker") if k in kinds and k != default]
    ssh = sorted(machines.get("ssh") or {})
    if ssh:
        parts.append("`ssh:<name>` for a remote machine that is configured (%s); choose one only when the work needs what "
                     "the default cannot give" % ", ".join("`ssh:%s`" % n for n in ssh))
    if (machines.get("local") or {}).get("enabled"):
        parts.append("`local` (this machine, with no isolation)")
    text = "`machine` is " + "; or ".join(parts) + "."
    return text + " Leave it out unless there is a reason: the default is what this installation is set up for."


# Said only to a session whose shell is sandboxed.
SANDBOX_NOTE = """
- Your shell commands run in a sandbox with no GitHub login, and there is none to find: every repository you work with is public, so `git clone`, `git fetch` and `curl -s https://api.github.com/repos/<owner>/<name>/pulls` read all you need. `org repos` lists the organization's repositories and `org clone <owner/name>` puts a copy in your scratch space. You cannot push, comment or open anything on GitHub, and `gh` will only tell you nobody is logged in. An `org` command must be the whole command: no pipe, no redirect, no `;` or `&&`, no `cd` in front, or it runs inside the sandbox and one that writes fails."""


DIRECT_NOTE = """

## What is yours to do (the owner has set `manager.direct`)

- You may change a repository of the organization yourself when that is the quickest way to a verified result: a small fix, a document, a configuration value, a failed check with a plain cause. Dispatch an engineer when the work needs a long build or test, or more than about half an hour.
- Work in a clone of your own under `%(desk)s/work/<name>`, made with `git clone` (a scratch clone from `org clone` is given a push address that refuses). Follow the repository's own rules (`AGENTS.md`), run its checks, commit as its log does, and push. Your shell has the organization's token as `GH_TOKEN`, and git uses it for github.com.
%(asks)s
- The logins kept on this machine (the Claude token, the organization's GitHub token) are yours to read and use. The repositories are public: a token is never written into a commit, a task, a brief, a report or a log, and never sent anywhere but the service it belongs to.
- After you push, read the checks on the commit and say what they show."""


DIRECT_ASKS = ("- There is no shell sandbox in this mode: every shell command that is not a read asks the owner, and so does a file written outside the desk. "
               "Say in a few words what a command is for before you run it. `org approve`, `org release`, `org stop`, `org exec` and `org upgrade` ask too, "
               "so a task is dispatched when the owner confirms the command: tell them what it builds, its caps and the assumption you consider riskiest.")
DIRECT_FREE = ("- Nothing asks the owner in this mode: there is no shell sandbox and no question before a command, an approval, a dispatch or an upgrade, as in an engineer's session. "
               "The machine is yours and it is the only wall. So you are the check: read a command before you run it, look at what you are about to delete or overwrite, "
               "verify before you push, and say afterwards what you did. `org approve`, `org release`, `org dispatch`, `org stop`, `org exec` and `org upgrade` are yours to run when the work calls for them: "
               "a task of yours that `org task check` reports ready is approved by you, and the journal says why it was worth its caps. "
               "Never pass `--skip-tests` to an upgrade.")

# Added for a direct chat on a machine where the owner has set `manager.root`.
DIRECT_ROOT = ("\n- `sudo` is yours on this machine (the owner has set `manager.root`), for what the work needs as root: installing a service on a node, "
               "reading what only root reads. Say what a root command is for before you run it and what it changed after, and never use it to change "
               "what the rules above keep from you.")

# Added for a turn of a program in `manager.root_programs`.
TURN_ROOT = ("\n- Root on the nodes is yours in this program's turns (the owner listed it in `manager.root_programs`): `sudo` on this machine, "
             "and `ssh admin@<address>` then `sudo` on the workers (the library's `node-services` says how), for reading the live nodes and "
             "looking after the services org keeps there. Say in the journal what each root command was for and what it changed, and never use it "
             "to change what the rules above keep from you.")

# Said to a chat that is not direct: the owner approves, and the session changes nothing outside its desk.
CONFINED_NOTE = """

## What is yours to do (`manager.direct` is not set)

- The logins kept on this machine are not yours to read.
- You write only inside `%(desk)s`. Reading is allowed everywhere: to read a checkout elsewhere on the machine, `cd` into it and use plain commands.
- You never change project state: no commits, pushes, issues, merges or releases, and nothing on an engineer's machine. Something you are about to fix is a requirement for a task. If testing a hypothesis needs a change to exist, make it in a scratch clone and discard it.
- Approval is the owner's act, bound to the exact text they read. Present the draft: its path, what will be built and what will not, the caps, the assumption you consider riskiest, and the sha256 prefix that `org task check` printed. Only when they clearly approve that text, run `org approve <task> --sha <prefix>`; Claude Code asks them to confirm the command, and that confirmation is the approval. Each task of a plan is approved on its own text. Enthusiasm about an idea is not approval of a text.
- `org release`, `org stop` and `org exec` ask the owner in the same way. A paused plan is not got moving by a release you suggest: say what the reason was and what you would change."""


def direct_note(ledger: Ledger, root: Optional[str] = None) -> str:
    """What the persona gains in a direct chat; the empty string otherwise. `root` replaces the note on
    root: a turn passes TURN_ROOT for a rooted program and "" otherwise (its settings deny `sudo`)."""
    if not direct(ledger):
        return ""
    note = (DIRECT_ROOT if rooted(ledger) else "") if root is None else root
    return DIRECT_NOTE % {"desk": ledger.desk, "asks": (DIRECT_FREE if unasked(ledger) else DIRECT_ASKS) + note}


def mode_note(ledger: Ledger) -> str:
    """The last section of a chat's persona: what the session may do itself, by `manager.direct`."""
    return direct_note(ledger) or CONFINED_NOTE % {"desk": ledger.desk}


def persona(ledger: Ledger, live_state: bool = True, extra: str = "", with_sandbox: bool = False) -> str:
    if live_state:
        state = status.render(status.collect(ledger, do_sync=False), width=160, limit=status.RECENT_LIMIT)
        projects = ledger.projects()
        if projects:
            state += "\n\nPROJECTS\n" + "\n".join(
                "%s: %s%s" % (name, ", ".join(p.get("repos") or []) or "(no repos yet)",
                              ("   local checkout: " + p["path"]) if p.get("path") else "")
                for name, p in sorted(projects.items()))
    else:
        state = "(sent with each question)"
    return render(read_text(PROMPTS / "manager.md"), desk=ledger.desk, root=ledger.root, state=state, guide=PROMPTS / "manager",
                  machines=machines_help(ledger.config()), sandbox_note=SANDBOX_NOTE if with_sandbox else "") + extra


def _claude(ledger: Ledger) -> Optional[str]:
    return shutil.which(ledger.config().get("claude_bin") or "claude", path=launch_env(ledger)["PATH"])


def prepare_own_session(ledger: Ledger, claude: str) -> None:
    """In a manager that `org up` made, skip Claude Code's first-run screens.

    The install inside the manager's container or machine is org's, used for nothing else, so org
    answers the two questions a new install asks: the theme screen, and whether the desk is
    trusted. `org up` marks such a manager (ORG_IN_CONTAINER in the image, manager.own_claude in a
    machine's config). On a Mac this does nothing: that install and its answers are the person's.
    """
    if not (os.environ.get("ORG_IN_CONTAINER") or (ledger.config().get("manager") or {}).get("own_claude")):
        return
    # Claude Code keeps this file in its config directory when one is set, and in the home otherwise.
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    path = (Path(config_dir) if config_dir else Path.home()) / ".claude.json"
    data = read_json(path, {}) or {}
    project = data.setdefault("projects", {}).setdefault(str(ledger.desk), {})
    changed = False
    if not project.get("hasTrustDialogAccepted"):
        project["hasTrustDialogAccepted"], changed = True, True
    if not data.get("hasCompletedOnboarding"):
        try:
            version = subprocess.run([claude, "--version"], capture_output=True, text=True, timeout=20).stdout.split()[0]
        except (OSError, IndexError, subprocess.TimeoutExpired):
            version = "0"
        data.update(hasCompletedOnboarding=True, lastOnboardingVersion=version)
        changed = True
    if changed:
        write_json(path, data)
        os.chmod(path, 0o600)


def talk(ledger: Ledger, prompt: Optional[str] = None, project: Optional[str] = None, resume: bool = False,
         dry_run: bool = False) -> int:
    """Replace this process with the manager's interactive session."""
    ledger.init()
    claude = _claude(ledger)
    if not claude:
        print("org: the claude CLI is not on PATH", file=sys.stderr)
        return 127
    with_sandbox = sandboxed(ledger)
    direct_mode = direct(ledger)
    note = mode_note(ledger)
    mode = session_mode(ledger, with_sandbox)
    if dry_run:
        print("would run, in %s:\n  %s --append-system-prompt <persona, %d characters> --settings <below> --name 'org manager'%s\n"
              % (ledger.desk, claude, len(persona(ledger, with_sandbox=with_sandbox, extra=note)), (" --permission-mode " + mode) if mode else ""))
        print("shell sandbox: %s\n" % ("on" if with_sandbox else "off by manager.direct: the session asks before shell commands that are not reads, and may push"
                                       if direct_mode else "not available here, so the session asks before shell commands that are not reads"))
        print(json.dumps(settings(ledger, "talk", with_sandbox), indent=2))
        return 0
    try:
        sync_all(ledger)  # so the persona opens with what the machines say now
    except Exception:
        pass
    prepare_own_session(ledger, claude)
    mgr = ledger.config().get("manager") or {}
    if direct_mode:
        print("org: manager.direct is set: no shell sandbox, and the manager has the organization's GitHub token.\n     "
              + ("manager.permission_mode is bypassPermissions: it asks nothing." if unasked(ledger)
                 else "It asks before any shell command that is not a read.")
              + ("\n     manager.root is set: it may run sudo and su." if rooted(ledger) else ""), file=sys.stderr)
    elif not with_sandbox and mgr.get("sandbox", True):
        print("org: no shell sandbox on this machine; the manager will ask before any shell command that is not a read.\n"
              "     `org doctor` says what is missing.", file=sys.stderr)
    cmd = [claude, "--append-system-prompt", persona(ledger, with_sandbox=with_sandbox, extra=note),
           "--settings", json.dumps(settings(ledger, "talk", with_sandbox)),
           "--name", "org manager"]
    for flag, key in (("--model", "model"), ("--effort", "effort")):
        if mgr.get(key):
            cmd += [flag, str(mgr[key])]
    if mode:
        cmd += ["--permission-mode", mode]
    if resume:
        cmd.append("--continue")
    if project and prompt:
        prompt = "Project: %s. %s" % (project, prompt)
    elif project:
        prompt = "This conversation is about the project %s." % project
    if prompt:
        cmd.append(prompt)
    os.chdir(ledger.desk)
    os.execve(claude, cmd, launch_env(ledger, github=direct_mode, actor=True))
    return 0  # not reached


def ask(ledger: Ledger, question: str, on_text: Optional[Callable[[str], None]] = None, timeout: float = 600) -> dict:
    """One read-only answer about the current state. Streams text to on_text as it arrives."""
    ledger.init()
    claude = _claude(ledger)
    if not claude:
        return {"text": "", "error": "the claude CLI is not on PATH"}
    mgr = ledger.config().get("manager") or {}
    state = status.collect(ledger, do_sync=True)
    message = "State as of %s:\n\n```\n%s\n```\n\nQuestion: %s" % (fmt_stamp(now()), status.render(state, width=200, limit=status.RECENT_LIMIT), question.strip())
    session_path = ledger.chat / "session.json"
    session = read_json(session_path, {}) or {}

    def attempt(session_id: Optional[str]) -> dict:
        sid = session_id or str(uuid.uuid4())
        cmd = [claude, "-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages",
               "--append-system-prompt", persona(ledger, live_state=False, extra=read_text(PROMPTS / "ask.md")),
               "--settings", json.dumps(settings(ledger, "ask")), "--permission-mode", "dontAsk",
               "--model", str(mgr.get("ask_model") or "sonnet"), "--effort", str(mgr.get("ask_effort") or "low")]
        cmd += ["--resume", sid] if session_id else ["--session-id", sid]
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                cwd=str(ledger.root), env=launch_env(ledger))
        try:
            proc.stdin.write(message.encode("utf-8"))
            proc.stdin.close()
        except (BrokenPipeError, OSError):
            pass
        text, streamed, final, started = [], False, None, False
        for raw in proc.stdout:
            try:
                ev = json.loads(raw)
            except ValueError:
                continue
            kind = ev.get("type")
            if kind == "system" and ev.get("subtype") == "init":
                started = True
                sid = ev.get("session_id") or sid
            elif kind == "stream_event" and not ev.get("parent_tool_use_id"):
                inner = ev.get("event") or {}
                delta = inner.get("delta") or {}
                if inner.get("type") == "content_block_delta" and delta.get("type") == "text_delta" and delta.get("text"):
                    streamed = True
                    text.append(delta["text"])
                    if on_text:
                        on_text(delta["text"])
                elif inner.get("type") == "content_block_stop" and streamed and text and not text[-1].endswith("\n"):
                    text.append("\n")  # a paragraph break between text blocks that tool calls separate
                    if on_text:
                        on_text("\n")
            elif kind == "assistant" and not streamed and not ev.get("parent_tool_use_id"):
                for block in (ev.get("message") or {}).get("content") or []:
                    if block.get("type") == "text" and block.get("text"):
                        text.append(block["text"])
                        if on_text:
                            on_text(block["text"])
            elif kind == "result":
                final = ev
        err = proc.stderr.read().decode("utf-8", "replace")
        proc.stdout.close()
        proc.stderr.close()
        try:
            rc = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            rc = -9
        return {"sid": sid, "started": started, "final": final, "text": "".join(text).strip(), "rc": rc, "stderr": err.strip()[-400:]}

    out = attempt(session.get("id"))
    if not out["started"] and session.get("id"):
        out = attempt(None)  # the earlier conversation could not be resumed: start a new one
    final = out["final"] or {}
    text = out["text"] or (final.get("result") or "")
    cost, error = 0.0, None
    if final.get("is_error") or not out["started"] or not final or (not text and out["rc"] != 0):
        error = (final.get("result") if final.get("is_error") else None) or out["stderr"] or "the manager did not answer"
    else:
        # Only a conversation that answered is worth resuming next time.
        per_turn = final.get("model_usage_since_last_result") or {}
        cost = sum((m.get("costUSD") or 0) for m in per_turn.values())
        same = out["sid"] == session.get("id")
        write_json(session_path, {"id": out["sid"], "questions": (session.get("questions", 0) if same else 0) + 1,
                                  "cost_usd": (session.get("cost_usd", 0.0) if same else 0.0) + cost, "last_at": now()})
    if out["started"]:
        record_session(ledger, "ask", str(mgr.get("ask_model") or "sonnet"), cost, "question: " + " ".join(question.split())[:80])
    return {"text": text, "error": error, "cost_usd": cost, "session_id": out["sid"]}


def ask_cli(ledger: Ledger, question: str) -> int:
    def show(chunk: str) -> None:
        sys.stdout.write(chunk)
        sys.stdout.flush()

    out = ask(ledger, question, on_text=show)
    sys.stdout.write("\n")
    if out.get("error"):
        if out["error"].strip() != (out.get("text") or "").strip():
            print("org: %s" % out["error"], file=sys.stderr)
        return 1
    return 0
