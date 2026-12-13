"""The dev box: a named container to work in through an editor on another machine.

    org box new <name>      make the box, or start it, hand it its logins, and say how to reach it
    org box ls              the dev boxes, beside the build boxes
    org box rm <name>       delete it

A build box (org/box.py) holds a copy of one working tree of this machine and is given back to
it at every command. A dev box holds its own clones and is nobody's copy: what is in it is the
box's, until it is pushed or the box is deleted. It is what someone pairs with an agent in, from
VS Code on another machine connected over SSH.

A dev box is a copy of the dev template, which is the box template (box.template) with
incus/dev.sh run in it: sshd that never listens, the logins' place in every shell, the agents'
settings, whole clones of the installation's repositories, and the editor's server and
extensions. The template is named after everything it is built from, so a change to any of it
is a new template at the next `org box new`, and a box is a copy of the template of its day.
Making a box is then a copy and a start: nothing is installed or downloaded.

What a box is handed, at every `org box new` (it is all gone from memory when the box stops):

    the two tokens          this installation's (org/secrets.py) unless the hand-over gives others,
                            into the box's memory, as dispatch puts an engineer's
    the git identity        this user's, unless the hand-over gives one
    an SSH public key       the one that may connect
    a Codex sign-in         only into a box that has none: Codex rewrites the file it is kept in

The agents' instructions for the workspace (its AGENTS.md) are not handed over: they are in the
template, written from incus/dev-agents.md, a role file kept in this repository as the
engineer's and the manager's are (org/prompts). What is one installation's in them, the
repositories and what each is, comes from the settings.

The hand-over is JSON on standard input (`org box new <name> --hand-over -`), so that a machine
which holds the logins (a laptop's Keychain) can make a box on one that does not. Nothing in it
is ever an argument or written to this machine's disk.

The containers are meant to be lifted out of org one day, all of them together: the templates
and their tools (incus/), the build cache, the build box, this dev box, the engineers'
containers and a project's CI container. This module keeps inside that set. It uses the Incus
transport, the box template (org/box.py), the build cache's offer (org/cache.py) and the two
tokens (org/secrets.py), and nothing of the ledger, of dispatch or of a run. Its settings are
one object, `machines.incus.dev` in config.json.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import box, cache, secrets
from .transport import Incus, TransportError

#: Where the dev stage's script is read from.
INCUS_DIR = box.INCUS_DIR
#: What a dev template is built from beside the box template and the settings.
SOURCE = "dev.sh"
#: The agents' instructions for a box's workspace, with {{workspace}} and {{repositories}} to fill in.
ROLE = "dev-agents.md"
#: machines.incus.dev, where config.json does not say otherwise. No repositories: an installation names its own.
DEFAULTS = {
    "workspace": "work",        # the folder under the box's home directory that holds the clones
    # Each repository cloned there: "owner/name", or {"repo": "owner/name", "tier": "PROD", "what": "one line"}
    # to say in the agents' instructions what it is and how carefully it is pushed to.
    "repos": [],
    "extensions": ["anthropic.claude-code", "openai.chatgpt"],   # VS Code extensions installed with the server
    "vscode_settings": {},      # laid over VS Code's settings for the box (its machine settings)
    "unasked": True,            # Claude Code in bypass mode, Codex with no approvals and no sandbox
    "claude_model": None,       # the model Claude Code starts on; None: its own default
    "agents_md": None,          # a file on this machine in place of incus/dev-agents.md
    "agents_preamble": None,    # put before the instructions, such as a line that imports a clone's own AGENTS.md
    "memory": "6GiB",           # a box's limits.memory; "none": no limit
}
#: On a dev template that was built to its end: its own name.
BUILT = "user.org.dev.template"
#: On a dev box: the name it was asked for under.
NAMED = "user.org.dev.name"
#: Its container is this before the name. Never the engineers' prefix (box._not_an_engineers).
PREFIX = "dev-"
#: What `org box new` runs for each SSH connection, in the box.
SSHD = "/usr/local/sbin/org-dev-sshd"

NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
REPO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*")
EXTENSION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*\.[A-Za-z0-9][A-Za-z0-9-]*")
WORKSPACE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\[\]-]*")
COMMIT_RE = re.compile(r"[0-9a-f]{40}")
MEMORY_RE = re.compile(r"none|[1-9][0-9]*(MiB|GiB)")
#: What a hand-over may hold. Anything else in it is refused: a misspelt key is not silently dropped.
HANDED = ("github_token", "claude_token", "authorized_key", "codex_auth", "git_name", "git_email")

# Run in the box, as its root, with the hand-over as JSON on its input. Everything it writes is
# under the home directory or in memory, but the SSH host key, which is the system's.
_TAKE = r'''
import json, os, subprocess, sys

d = json.load(sys.stdin)
home = os.path.expanduser("~")


def put(path, text, mode=0o600, missing_only=False):
    if missing_only and os.path.exists(path) and os.path.getsize(path) > 0:
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path + ".new", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.chmod(path + ".new", mode)
    os.replace(path + ".new", path)


# The tokens: memory when the box gives it (/run is a tmpfs), as dispatch puts an engineer's.
secrets = os.environ.get("ORG_SECRETS_DIR") or "/run/org"
os.makedirs(secrets, mode=0o700, exist_ok=True)
os.chmod(secrets, 0o700)
for key, name in (("github_token", "github-token"), ("claude_token", "claude-token")):
    if d.get(key):
        put(os.path.join(secrets, name), d[key].strip() + "\n")
if d.get("authorized_key"):
    os.makedirs(os.path.join(home, ".ssh"), mode=0o700, exist_ok=True)
    put(os.path.join(home, ".ssh", "authorized_keys"), d["authorized_key"].strip() + "\n")
if d.get("codex_auth"):
    put(os.path.join(home, ".codex", "auth.json"), d["codex_auth"], missing_only=True)
workspace = os.path.join(home, d["workspace"])
os.makedirs(workspace, exist_ok=True)
# The agents' instructions: when the template is built, and again in a new box, so that a box
# made today has them as they are today. Never into a box that exists: they may be edited there.
if d.get("agents_md"):
    put(os.path.join(workspace, "AGENTS.md"), d["agents_md"], 0o644)
if d.get("git_name") and d.get("git_email"):
    for key, value in (("user.name", d["git_name"]), ("user.email", d["git_email"])):
        subprocess.run(["git", "config", "--global", key, value], stdin=subprocess.DEVNULL, capture_output=True)

# The box's own SSH host key: a template has none, so that no two boxes share one.
own = os.environ.get("ORG_DEV_SSH_DIR")
pub = os.path.join(own or "/etc/ssh", "ssh_host_ed25519_key.pub")
if not os.path.exists(pub):
    try:
        if own:
            os.makedirs(own, exist_ok=True)
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", pub[:-4]], stdin=subprocess.DEVNULL, capture_output=True)
        else:
            subprocess.run(["ssh-keygen", "-A"], stdin=subprocess.DEVNULL, capture_output=True)
    except OSError:
        pass
try:
    with open(pub) as f:
        host_key = " ".join(f.read().split()[:2])
except OSError:
    host_key = ""

# A new box's clones came with the template, on their branches' tips of that day. They are
# brought forward all at once and behind this command, which does not wait: `.updated` in the
# workspace says when they are done, and names any that could not be.
if d.get("new"):
    script = r"""
rm -f .updated .updating
for i in $(seq 1 50); do getent hosts github.com >/dev/null 2>&1 && break; sleep 0.2; done
for r in */; do
  [ -d "$r.git" ] || continue
  { git -C "$r" fetch -q origin && git -C "$r" merge -q --ff-only "@{u}"; } >/dev/null 2>&1 || echo "not-updated=${r%/}" >>.updating &
done
wait; touch .updating; mv .updating .updated
"""
    subprocess.Popen(["sh", "-c", script], cwd=workspace, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)
print(json.dumps({"host_key": host_key, "home": home}))
'''


class DevBoxError(Exception):
    pass


def say(message: str) -> None:
    """What a box says of itself goes to stderr: stdout is the answer's alone."""
    sys.stderr.write("org: %s\n" % message)
    sys.stderr.flush()


def settings(cfg: dict) -> dict:
    """machines.incus.dev over the defaults, checked: every value here ends up in a line of shell
    or in a container's name, so one that is not of its shape is refused, by name."""
    incus = (cfg.get("machines") or {}).get("incus")
    own = incus.get("dev") if isinstance(incus, dict) else None
    if own is not None and not isinstance(own, dict):
        raise DevBoxError("machines.incus.dev must be an object, not %s" % json.dumps(own))
    unknown = sorted(k for k in (own or {}) if k not in DEFAULTS and not k.startswith("_"))
    if unknown:
        raise DevBoxError("machines.incus.dev has %s; it knows %s" % (", ".join("`%s`" % k for k in unknown), ", ".join(sorted(DEFAULTS))))
    s = dict(DEFAULTS, **{k: v for k, v in (own or {}).items() if k in DEFAULTS and v is not None})

    def words(key, shape, what):
        value = s[key]
        if not isinstance(value, list) or not all(isinstance(v, str) and shape.fullmatch(v) for v in value):
            raise DevBoxError("machines.incus.dev.%s must be a list of %s, not %s" % (key, what, json.dumps(value)))

    words("extensions", EXTENSION_RE, "VS Code extension ids (publisher.name)")
    if not isinstance(s["repos"], list):
        raise DevBoxError("machines.incus.dev.repos must be a list, not %s" % json.dumps(s["repos"]))
    for entry in s["repos"]:
        noted = entry if isinstance(entry, dict) else {"repo": entry}
        if (sorted(k for k in noted if k not in ("repo", "tier", "what")) or not isinstance(noted.get("repo"), str)
                or not REPO_RE.fullmatch(noted["repo"])
                or not all(isinstance(noted.get(k, ""), str) and "\n" not in noted.get(k, "") for k in ("tier", "what"))):
            raise DevBoxError("machines.incus.dev.repos: %s is not \"owner/name\" or {\"repo\": \"owner/name\"} with a "
                              "`tier` and a `what` of one line at most" % json.dumps(entry))
    for key in ("agents_md", "agents_preamble"):
        if s[key] is not None and not isinstance(s[key], str):
            raise DevBoxError("machines.incus.dev.%s must be text, not %s" % (key, json.dumps(s[key])))
    if not isinstance(s["workspace"], str) or not WORKSPACE_RE.fullmatch(s["workspace"]):
        raise DevBoxError("machines.incus.dev.workspace must be one folder's name, not %s" % json.dumps(s["workspace"]))
    if s["claude_model"] is not None and not (isinstance(s["claude_model"], str) and MODEL_RE.fullmatch(s["claude_model"])):
        raise DevBoxError("machines.incus.dev.claude_model must be a model's name, not %s" % json.dumps(s["claude_model"]))
    if not isinstance(s["vscode_settings"], dict):
        raise DevBoxError("machines.incus.dev.vscode_settings must be an object, not %s" % json.dumps(s["vscode_settings"]))
    if not isinstance(s["unasked"], bool):
        raise DevBoxError("machines.incus.dev.unasked must be true or false, not %s" % json.dumps(s["unasked"]))
    if not isinstance(s["memory"], str) or not MEMORY_RE.fullmatch(s["memory"]):
        raise DevBoxError("machines.incus.dev.memory must be none or a size such as 6GiB, not %s" % json.dumps(s["memory"]))
    return s


def repos(s: dict) -> List[dict]:
    """The repositories of the settings, each as {"repo": "owner/name", "tier": ..., "what": ...}."""
    return [dict({"tier": "", "what": ""}, **(entry if isinstance(entry, dict) else {"repo": entry})) for entry in s["repos"]]


def instructions(s: dict) -> str:
    """The workspace's AGENTS.md: the role file, with the installation's own filled in."""
    try:
        text = Path(s["agents_md"]).expanduser().read_text() if s["agents_md"] else (INCUS_DIR / ROLE).read_text()
    except OSError as e:
        raise DevBoxError("the agents' instructions cannot be read: %s" % e)
    rows = ["| Folder | Tier | What it is |", "|---|---|---|"]
    rows += ["| `%s` | %s | %s |" % (r["repo"].split("/", 1)[1], r["tier"].replace("|", "\\|"), r["what"].replace("|", "\\|")) for r in repos(s)]
    table = "\n".join(rows) if s["repos"] else "None is cloned here yet."
    text = text.replace("{{workspace}}", s["workspace"]).replace("{{repositories}}", table)
    return (s["agents_preamble"].rstrip("\n") + "\n\n" if s["agents_preamble"] else "") + text


def stage_env(s: dict, vscode: Optional[str]) -> str:
    """The lines of shell written above incus/dev.sh: what the dev stage is told."""
    told = [("ORG_DEV_WORKSPACE", s["workspace"]), ("ORG_DEV_REPOS", " ".join(r["repo"] for r in repos(s))), ("ORG_DEV_VSCODE", vscode or ""),
            ("ORG_DEV_EXTENSIONS", " ".join(s["extensions"]) if vscode else ""),
            ("ORG_DEV_VSCODE_SETTINGS", json.dumps(s["vscode_settings"], sort_keys=True)),
            ("ORG_DEV_UNASKED", "1" if s["unasked"] else "0"), ("ORG_DEV_CLAUDE_MODEL", s["claude_model"] or "")]
    return "".join("%s=%s\n" % (key, shlex.quote(value)) for key, value in told)


def template_name(s: dict, vscode: Optional[str]) -> str:
    """Named after all it is built from: the box template, the dev stage and what the stage is told."""
    seen = hashlib.sha256()
    seen.update(box.template_name().encode())
    seen.update((INCUS_DIR / SOURCE).read_bytes())
    seen.update(stage_env(s, vscode).encode())
    return "org-dev-%s" % seen.hexdigest()[:12]


def _built(name: str) -> Optional[bool]:
    info = Incus.info(name)
    return None if info is None else bool((info.get("expanded_config") or {}).get(BUILT))


def _take(tr: Incus, handed: dict, timeout: float = 120) -> dict:
    """Give the container behind `tr` what `handed` holds, over its input, and return what it says of itself."""
    p = tr.run("python3 -c %s" % shlex.quote(_TAKE), input=json.dumps(handed).encode(), timeout=timeout, check=False)
    if p.returncode != 0:
        raise DevBoxError("%s did not take what it was handed: %s" % (tr.name, p.stderr.decode("utf-8", "replace").strip()[-300:]))
    try:
        return json.loads(p.stdout.decode("utf-8", "replace").strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise DevBoxError("%s did not say what it took" % tr.name)


def template(cfg: dict, vscode: Optional[str] = None, github_token: str = "", log=say) -> str:
    """The name of the dev template for the settings and the files as they are now, built first
    if it is not here. Built under its own name and marked only at its end, so one that was not
    built to its end is never copied."""
    s = settings(cfg)
    name = box._not_an_engineers(cfg, template_name(s, vscode))
    if _built(name):
        return name
    with box._lock("dev-template") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # two first boxes at once: one builds, the other waits and finds it
        state = _built(name)
        if state:
            return name
        if state is False:
            log("box: %s was not built to its end; building it again" % name)
            Incus.delete(name)
        base = box.template(cfg, log)
        log("box: building the dev template %s, a copy of %s (a few minutes, once)" % (name, base))
        # A copy carries its source's settings. The mark that says "a built box template" is taken
        # off, or `org box ls` would call this, and every box made of it, a box template of an earlier day.
        tr = Incus.create(base, name, {box.BUILT: ""})
        # The GitHub token, in the container's memory for the clones only: it is gone when it stops.
        _take(tr, {"workspace": s["workspace"], "github_token": github_token or secrets.github_token(), "agents_md": instructions(s)})
        script = stage_env(s, vscode) + (INCUS_DIR / SOURCE).read_text()
        made = subprocess.run(["incus", "exec", tr.target, "-T", "--", "sh", "-s"], input=script.encode(), stdout=subprocess.PIPE, stderr=sys.stderr)
        facts = made.stdout.decode("utf-8", "replace").splitlines()
        failed = [line[len("failed="):] for line in facts if line.startswith("failed=")]
        login = [line for line in facts if line.startswith("login=")]
        Incus.stop(name)
        if made.returncode != 0 or failed or login != ["login=no"]:
            why = ("these did not finish: %s" % "; ".join(failed) if failed
                   else "it has a login in it; a template must be blank" if made.returncode == 0 else "the dev stage did not finish")
            raise DevBoxError("the dev template %s is not used: %s. It is left for a look; the next `org box new` builds it again." % (name, why))
        Incus.set_config(name, BUILT, name)
        log("box: %s is ready" % name)
    return name


def container(name: str) -> str:
    if not NAME_RE.fullmatch(name):
        raise DevBoxError("a box's name is lower-case letters, digits and hyphens, at most 40: %r" % name)
    return PREFIX + name


def hand_over(text: str) -> dict:
    """The hand-over as it was read from standard input: an object of the keys in `HANDED`, each text."""
    try:
        handed = json.loads(text) if text.strip() else {}
    except ValueError:
        raise DevBoxError("the hand-over is not JSON")
    if not isinstance(handed, dict) or not all(isinstance(v, str) for v in handed.values()):
        raise DevBoxError("the hand-over must be an object whose values are text")
    unknown = sorted(k for k in handed if k not in HANDED)
    if unknown:
        raise DevBoxError("the hand-over has %s; it knows %s" % (", ".join("`%s`" % k for k in unknown), ", ".join(HANDED)))
    return handed


def _local(argv: List[str]) -> str:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=20)
        return p.stdout.strip() if p.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def new(name: str, cfg: dict, handed: Optional[dict] = None, vscode: Optional[str] = None,
        memory: Optional[str] = None, log=say) -> dict:
    """The dev box `name`: running, holding its logins, and told of the build cache. Made when
    there is none. Returns how to reach it: its container, the SSH host key it answers with, the
    command that is one connection's sshd, and the folder to open."""
    s = settings(cfg)
    handed = dict(handed or {})
    if vscode is not None and not COMMIT_RE.fullmatch(vscode):
        raise DevBoxError("--vscode takes the commit of a VS Code build (40 hex digits), not %r" % vscode)
    memory = memory or s["memory"]
    if not MEMORY_RE.fullmatch(memory):
        raise DevBoxError("--memory takes none or a size such as 6GiB, not %r" % memory)
    c = box._not_an_engineers(cfg, container(name))
    with box._lock(c) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        created = Incus.info(c) is None
        if created:
            base = template(cfg, vscode, handed.get("github_token", ""), log)
            config = {NAMED: name, BUILT: ""}  # the copy is a box, not the template it was made of
            if memory != "none":
                config["limits.memory"] = memory
            log("box: making %s, a copy of %s" % (c, base))
            tr = Incus.create(base, c, config)
        else:
            tr = Incus.start(c)
        give: Dict[str, object] = {"workspace": s["workspace"], "new": created, "agents_md": instructions(s) if created else ""}
        # The tokens this installation was handed, unless the hand-over brings its own; never a login found here.
        give["github_token"] = handed.get("github_token") or secrets.github_token()
        give["claude_token"] = handed.get("claude_token") or secrets.claude_token()
        give["git_name"] = handed.get("git_name") or _local(["git", "config", "--global", "user.name"])
        give["git_email"] = handed.get("git_email") or _local(["git", "config", "--global", "user.email"])
        for key in ("authorized_key", "codex_auth"):
            give[key] = handed.get(key, "")
        for key, what in (("github_token", "GitHub token"), ("claude_token", "Claude token")):
            if not give[key]:
                log("warning: this side has no %s and the hand-over brought none; the box keeps what it has" % what)
        said = _take(tr, give)
    # At every `new`, as at every resume of a run: the cache's address may have changed.
    cache.offer(tr, cfg, log, again=True)
    return {"name": name, "container": c, "created": created, "host_key": said.get("host_key") or "", "sshd": SSHD,
            "user": "root", "folder": "%s/%s" % (said.get("home") or "/root", s["workspace"])}


def listing() -> List[Tuple[str, str, str]]:
    """(container, status, what it is) of every dev box and dev template on this machine."""
    p = Incus.incus(["list", "--format", "json"], 60)
    if p.returncode != 0:
        raise TransportError("incus list failed: %s" % p.stderr.decode("utf-8", "replace").strip()[-300:])
    out = []
    for entry in json.loads(p.stdout.decode("utf-8", "replace") or "[]"):
        config = entry.get("expanded_config") or {}
        if config.get(NAMED):
            out.append((entry["name"], str(entry.get("status")), "dev box %s" % config[NAMED]))
        elif config.get(BUILT):
            out.append((entry["name"], "template", "of dev boxes. One that no box is made from any more: incus delete %s" % entry["name"]))
    return sorted(out)


def remove(name: str, cfg: dict, log=say) -> bool:
    """Delete the dev box `name`. False when there is none."""
    c = box._not_an_engineers(cfg, container(name))
    info = Incus.info(c)
    if info is None:
        return False
    if not (info.get("expanded_config") or {}).get(NAMED):
        raise DevBoxError("%s is not a dev box of org's making; it is left alone" % c)
    Incus.delete(c)
    log("box: %s deleted" % c)
    return True


def main(args, cfg: dict) -> int:
    """`org box new` and `org box rm <name>`."""
    try:
        if args.action == "rm":
            if not remove(args.name, cfg):
                say("box: there is no dev box %s (org box ls)" % args.name)
                return 1
            return 0
        handed = hand_over(sys.stdin.read()) if args.hand_over == "-" else {}
        facts = new(args.name, cfg, handed, args.vscode, args.memory)
        if args.json:
            print(json.dumps(facts))
        else:
            print("%s: incus exec %s -- bash -l   (folder %s)" % (facts["name"], facts["container"], facts["folder"]))
        return 0
    except (DevBoxError, box.BoxError, TransportError) as e:
        say("box: %s" % e)
        return 1
