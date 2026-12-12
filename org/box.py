"""The build box: a container to build and test in, for someone working on this machine.

    org box run -- bazel test //...     run a command in this working tree's box, making it first
    org box ls                          the boxes and their templates on this machine
    org box rm                          delete this working tree's box; the next run makes a new one

A box is what an engineer's container is, without a run: a copy of a template built by
incus/template.sh (incus/bootstrap.sh and the tools of incus/template.json), told of the build
cache as dispatch tells an engineer (org/cache.py), with each command started in the delegated
session dispatch starts a runner in (Incus.session_argv).

What it is given of this machine is a copy of the git working tree the command was given in,
at the tree's own path: the repository's branches and their history once, as a git pack, and
before every command whatever is new since, so that the copy is the tree as it stands, files
not yet committed included (ignored ones never). Nothing of this machine is mounted, so nothing
a command writes in the box comes back, and nothing is written to the repository here: the
commit that stands for uncommitted files is made in a scratch directory.

It is handed what dispatch hands an engineer's container to act on GitHub (push_logins): the
organization's GitHub token, in the box's memory, and this user's git name. A command there
has the token as GH_TOKEN, so `git fetch` and `git push` work in the copy, whose `origin` is
the tree's. The Claude token is not handed over.

There is one box per working tree, kept between commands so that Bazel's server and its output
tree are still there for the next one. The template is named after the files it is built from:
a change to any of them is a new template with the next `org box run`, and boxes made before
stay copies of the old one until `org box rm`.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import List, Optional, Tuple

from . import cache, dispatch
from .backends.incus import DEFAULTS as ENGINEERS
from .transport import Incus, TransportError

#: Where the template's script, the bootstrap and the tools are read from.
INCUS_DIR = Path(__file__).resolve().parents[1] / "incus"
#: What a template is built from, and so what it is named after.
SOURCES = ("template.sh", "bootstrap.sh", "template.json")
#: What a box may use of this machine's memory unless --memory says otherwise: an engineer's share.
MEMORY = "6GiB"
#: Put before the tree's path to say where its copy is in the box: nothing, so the same path. A test gives one.
INSIDE = ""
#: On a template that was built to its end: what it was built from.
BUILT = "user.org.box.template"
#: On a box: the working tree of this machine it holds a copy of.
HOLDS = "user.org.box.dir"


class BoxError(Exception):
    pass


def say(message: str) -> None:
    """What the box says of itself goes to stderr: stdout is the command's alone."""
    sys.stderr.write("org: %s\n" % message)
    sys.stderr.flush()


def _lock(name: str):
    folder = Path.home() / ".cache" / "org"
    folder.mkdir(parents=True, exist_ok=True)
    return open(folder / ("%s.lock" % name), "w")


def _not_an_engineers(cfg: dict, name: str) -> str:
    """The engineers' prefix marks what a run may be asked to delete, and a box is never that."""
    prefix = str(((cfg.get("machines") or {}).get("incus") or {}).get("prefix") or ENGINEERS["prefix"])
    if name.startswith(prefix):
        raise BoxError("%s starts with the engineers' prefix `%s` (machines.incus.prefix)" % (name, prefix))
    return name


def template_name() -> str:
    seen = hashlib.sha256()
    for source in SOURCES:
        seen.update((INCUS_DIR / source).read_bytes())
    return "org-box-%s" % seen.hexdigest()[:12]


def template(cfg: dict, log=say) -> str:
    """The name of the template for the files as they are now, built first if it is not here."""
    name = _not_an_engineers(cfg, template_name())

    def built() -> Optional[bool]:
        info = Incus.info(name)
        return None if info is None else bool((info.get("expanded_config") or {}).get(BUILT))

    if built():
        return name
    with _lock("box-template") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # two first runs at once: one builds, the other waits and finds it
        state = built()
        if state:
            return name
        if state is False:
            log("box: %s was not built to its end; building it again" % name)
            Incus.delete(name)
        tools = subprocess.run([sys.executable, str(INCUS_DIR / "template_env.py")],
                               input=(INCUS_DIR / "template.json").read_bytes(), capture_output=True)
        if tools.returncode != 0:
            raise BoxError("incus/template.json: %s" % tools.stderr.decode("utf-8", "replace").strip())
        made = subprocess.run(["bash", str(INCUS_DIR / "template.sh"), name], stdin=subprocess.DEVNULL, stdout=sys.stderr,
                              env=dict(os.environ, ORG_TEMPLATE_ENV=tools.stdout.decode("utf-8", "replace")))
        if made.returncode != 0:
            raise BoxError("the template %s was not built (above). It is left for a look; the next `org box run` builds it again." % name)
        Incus.set_config(name, BUILT, name)
    return name


def tree_of(cwd: Path) -> Path:
    """The git working tree a command given in `cwd` is about. A box holds a copy of one."""
    try:
        p = subprocess.run(["git", "-C", str(cwd), "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    except FileNotFoundError:
        raise BoxError("`git` is not installed on this machine")
    if p.returncode != 0 or not p.stdout.strip():
        raise BoxError("%s is not in a git working tree, and a box is given a copy of one" % cwd)
    return Path(p.stdout.strip())


def _git(root: Path, args: List[str], env: Optional[dict] = None, input: Optional[str] = None) -> str:
    p = subprocess.run(["git", "-C", str(root)] + args, capture_output=True, env=env, input=None if input is None else input.encode())
    if p.returncode != 0:
        raise BoxError("git %s in %s: %s" % (args[0], root, p.stderr.decode("utf-8", "replace").strip()[-300:]))
    return p.stdout.decode("utf-8", "replace").strip()


def snapshot(root: Path, scratch: Path) -> Tuple[str, Optional[str], dict]:
    """The commit that is the working tree as it stands, the branch to be on there (none unless
    that commit is the branch's own), and the environment git finds the commit in.

    Files that differ from HEAD (new ones too, ignored ones never) make a commit on top of HEAD.
    It is made with an index and an object directory under `scratch`, so the repository, which
    other working trees share, is only read. The same files make the same commit again."""
    head, tree, when = _git(root, ["show", "-s", "--format=%H %T %ct", "HEAD"]).split()
    index, objects = (_git(root, ["rev-parse", "--path-format=absolute", "--git-path", what]) for what in ("index", "objects"))
    (scratch / "objects").mkdir()
    if os.path.exists(index):
        shutil.copy(index, scratch / "index")  # git's own record of what it has already read: only changed files are read again
    env = dict(os.environ, GIT_INDEX_FILE=str(scratch / "index"), GIT_OBJECT_DIRECTORY=str(scratch / "objects"),
               GIT_ALTERNATE_OBJECT_DIRECTORIES=objects, GIT_AUTHOR_NAME="org box", GIT_AUTHOR_EMAIL="box@org.invalid",
               GIT_COMMITTER_NAME="org box", GIT_COMMITTER_EMAIL="box@org.invalid",
               GIT_AUTHOR_DATE="@%s +0000" % when, GIT_COMMITTER_DATE="@%s +0000" % when)
    _git(root, ["add", "-A"], env)
    now = _git(root, ["write-tree"], env)
    if now == tree:
        on = subprocess.run(["git", "-C", str(root), "symbolic-ref", "-q", "--short", "HEAD"], capture_output=True, text=True)
        return head, on.stdout.strip() or None, env
    return _git(root, ["commit-tree", now, "-p", head, "-m", "org box: %s as it stood, not committed" % root], env), None, env


def sync(tr: Incus, root: Path, log=say) -> None:
    """Make the box's copy of `root` what `root` is now, and its branches what they are here.

    The box says which commits it has, and is sent a pack of what it lacks: everything the first
    time, what is new after. Then it checks out the commit of `snapshot`, which changes only the
    files that differ, and removes what the last command left that git does not ignore."""
    there = shlex.quote(INSIDE + str(root))
    with tempfile.TemporaryDirectory(prefix="org-box-") as scratch:
        commit, branch, env = snapshot(root, Path(scratch))
        refs = [line.split(" ", 1) for line in
                _git(root, ["for-each-ref", "--format=%(objectname) %(refname)", "refs/heads", "refs/remotes"]).splitlines()
                if not line.endswith("/HEAD")]
        has = set(tr.run("[ -d %s/.git ] && cd %s && { git rev-parse -q --verify HEAD; git for-each-ref --format='%%(objectname)'; }; true"
                         % (there, there)).stdout.decode("utf-8", "replace").split())
        wanted = {commit} | {sha for sha, _ in refs}
        if wanted - has:
            if not has:
                log("box: copying %s and its repository into %s, once" % (root, tr.name))
            here = _git(root, ["cat-file", "--batch-check=%(objectname) %(objecttype)"], env, input="".join("%s\n" % sha for sha in sorted(has)))
            revs = Path(scratch) / "revs"
            revs.write_text("".join("%s\n" % sha for sha in sorted(wanted))
                            + "".join("^%s\n" % line.split()[0] for line in here.splitlines() if line.endswith(" commit")))
            with open(revs, "rb") as asked:
                pack = subprocess.Popen(["git", "-C", str(root), "pack-objects", "--revs", "--stdout", "-q"],
                                        stdin=asked, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
            got = subprocess.run(tr.argv("mkdir -p %s && cd %s && { [ -d .git ] || git init -q; } && git index-pack --stdin >/dev/null" % (there, there)),
                                 stdin=pack.stdout, capture_output=True)
            pack.stdout.close()
            said = pack.stderr.read() + got.stderr
            if pack.wait() != 0 or got.returncode != 0:
                raise BoxError("%s was not copied into %s: %s" % (root, tr.name, said.decode("utf-8", "replace").strip()[-300:]))
        # Off any branch first, so that every branch can be moved to where it is here.
        steps = ["cd %s" % there, "git checkout -q -f --detach %s" % commit, "git update-ref --stdin"]
        if branch:
            steps.append("git checkout -q %s --" % shlex.quote(branch))
        steps.append("git clean -q -fd")
        origin = subprocess.run(["git", "-C", str(root), "config", "--get", "remote.origin.url"], capture_output=True, text=True).stdout.strip()
        if origin:
            steps.append("git config remote.origin.url %s && git config remote.origin.fetch '+refs/heads/*:refs/remotes/origin/*'" % shlex.quote(origin))
        tr.run(" && ".join(steps), input="".join("update %s %s\n" % (name, sha) for sha, name in refs).encode(), timeout=600)


def box_name(root: Path) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", root.name.lower()).strip("-")[:40] or "dir"
    return "box-%s-%s" % (slug, hashlib.sha256(str(root).encode()).hexdigest()[:8])


def open_box(root: Path, cfg: dict, memory: str = MEMORY, log=say) -> Incus:
    """The box for the working tree `root`: running, holding the tree as it is now, and told of
    the build cache. Made when there is none."""
    name = _not_an_engineers(cfg, box_name(root))
    with _lock(name) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if Incus.info(name) is None:
            base = template(cfg, log)
            config = {HOLDS: str(root)}
            if memory != "none":
                config["limits.memory"] = memory
            log("box: making %s for %s" % (name, root))
            tr = Incus.create(base, name, config)
        else:
            tr = Incus.start(name)
        sync(tr, root, log)
        # The token is in the box's memory and goes when the box stops, so it is handed over at
        # every command, with only what went wrong said of it.
        dispatch.push_logins(tr, {}, True, lambda line: log(line) if line.startswith("warning") else None)
    # At every command, as at every resume of a run: the cache's address may have changed.
    cache.offer(tr, cfg, log, again=True)
    return tr


def run(tr: Incus, cwd: Path, command: List[str]) -> int:
    """The command in the box, in its copy of `cwd`, with this process's input and output. Returns its status."""
    script = ('t="${ORG_SECRETS_DIR:-/run/org}/github-token"; [ -s "$t" ] && export GH_TOKEN="$(cat "$t")"; cd %s && exec %s'
              % (shlex.quote(INSIDE + str(cwd)), " ".join(shlex.quote(word) for word in command)))
    try:
        return subprocess.call(tr.session_argv(script))
    except FileNotFoundError:
        raise BoxError("`incus` is not installed on this machine")


def listing() -> List[Tuple[str, str, str]]:
    """(name, status, what it is) of every box and box template on this machine."""
    p = Incus.incus(["list", "--format", "json"], 60)
    if p.returncode != 0:
        raise TransportError("incus list failed: %s" % p.stderr.decode("utf-8", "replace").strip()[-300:])
    out, now = [], template_name()
    for entry in json.loads(p.stdout.decode("utf-8", "replace") or "[]"):
        config = entry.get("expanded_config") or {}
        if config.get(HOLDS):
            out.append((entry["name"], str(entry.get("status")), config[HOLDS]))
        elif config.get(BUILT):
            out.append((entry["name"], "template", "current" if entry["name"] == now else "an earlier one: incus delete %s" % entry["name"]))
    return sorted(out)


def main(args, cfg: dict) -> int:
    cwd = Path.cwd().resolve()
    try:
        if args.action == "ls":
            for row in listing():
                print("%-52s %-9s %s" % row)
            return 0
        root = tree_of(cwd)
        if args.action == "rm":
            name = box_name(root)
            if Incus.info(name) is None:
                say("box: there is no box for %s" % root)
                return 0
            Incus.delete(name)
            say("box: %s deleted" % name)
            return 0
        command = args.command[1:] if args.command[:1] == ["--"] else args.command
        if not command:
            say("box: nothing to run. org box run -- <command>")
            return 2
        return run(open_box(root, cfg, args.memory), cwd, command)
    except (BoxError, TransportError) as e:
        say("box: %s" % e)
        return 1
