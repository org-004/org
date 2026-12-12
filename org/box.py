"""The build box: a container to build and test in, for someone working on this machine.

    org box run -- bazel test //...     run a command in this directory's box, making it first
    org box ls                          the boxes and their templates on this machine
    org box rm                          delete this directory's box; the next run makes a new one

A box is what an engineer's container is, without a run: a copy of a template built by
incus/template.sh (incus/bootstrap.sh and the tools of incus/template.json), told of the build
cache as dispatch tells an engineer (org/cache.py), with each command started in the delegated
session dispatch starts a runner in (Incus.session_argv). What it has that an engineer's
container must never have is a directory of this machine: the git working tree the command was
given in is mounted at its own path, and this user is the box's root, so what a build writes
there belongs to this user. No token is copied in.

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
import subprocess
import sys
from pathlib import Path
from typing import List, Optional, Tuple

from . import cache
from .backends.incus import DEFAULTS as ENGINEERS
from .transport import Incus, TransportError

#: Where the template's script, the bootstrap and the tools are read from.
INCUS_DIR = Path(__file__).resolve().parents[1] / "incus"
#: What a template is built from, and so what it is named after.
SOURCES = ("template.sh", "bootstrap.sh", "template.json")
#: What a box may use of this machine's memory unless --memory says otherwise: an engineer's share.
MEMORY = "6GiB"
#: Where root's permission to map a user into a container is written.
ID_FILES = ("/etc/subuid", "/etc/subgid")
#: On a template that was built to its end: what it was built from.
BUILT = "user.org.box.template"
#: On a box: the directory of this machine it holds.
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


def where(cwd: Path) -> Tuple[Path, Optional[Path]]:
    """The directory a box holds for a command given in `cwd`: its git working tree, or `cwd`
    itself outside one. With it, the repository's own directory when that lies elsewhere (a linked
    worktree keeps its history in the checkout it was added from), or git would not work inside."""
    def git(*args: str) -> Optional[str]:
        try:
            p = subprocess.run(["git", "-C", str(cwd), "rev-parse"] + list(args), capture_output=True, text=True)
        except FileNotFoundError:
            return None
        return p.stdout.strip() or None if p.returncode == 0 else None

    top = git("--show-toplevel")
    if not top:
        return cwd, None
    root, common = Path(top), git("--path-format=absolute", "--git-common-dir")
    if not common or Path(common) == root or root in Path(common).parents:
        return root, None
    return root, Path(common)


def box_name(root: Path) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", root.name.lower()).strip("-")[:40] or "dir"
    return "box-%s-%s" % (slug, hashlib.sha256(str(root).encode()).hexdigest()[:8])


def _mappable(uid: int, gid: int) -> None:
    """Incus maps this user to the box's root only where root may map it: an entry for it in
    /etc/subuid and /etc/subgid. Without one the box does not start, and Incus's words for it
    name neither file."""
    lacking = []
    for path, wanted in zip(ID_FILES, (uid, gid)):
        found = False
        try:
            for line in Path(path).read_text().splitlines():
                who, first, count = (line.split(":") + ["", ""])[:3]
                if who in ("root", "0") and first.isdigit() and count.isdigit() and int(first) <= wanted < int(first) + int(count):
                    found = True
        except OSError:
            pass
        if not found:
            lacking.append("echo root:%d:1 | sudo tee -a %s" % (wanted, path))
    if lacking:
        raise BoxError("a box mounts this directory as its own root's, and this machine does not yet let Incus map "
                       "this user into a container. Once per machine, as root:\n  %s" % "\n  ".join(lacking))


def open_box(root: Path, common: Optional[Path], cfg: dict, memory: str = MEMORY, log=say) -> Incus:
    """The box that holds `root`, running and told of the build cache; made when there is none."""
    name = _not_an_engineers(cfg, box_name(root))
    with _lock(name) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if Incus.info(name) is None:
            uid, gid = os.getuid(), os.getgid()
            _mappable(uid, gid)
            base = template(cfg, log)
            # This user is the box's root, so a file a build writes in the directory is this user's.
            config = {"raw.idmap": "uid %d 0\ngid %d 0" % (uid, gid), HOLDS: str(root)}
            if memory != "none":
                config["limits.memory"] = memory
            log("box: making %s for %s" % (name, root))
            tr = Incus.create(base, name, config)
            try:
                for device, path in (("tree", root), ("git", common)):
                    if path is not None:
                        Incus.ok(["config", "device", "add", name, device, "disk", "source=%s" % path, "path=%s" % path],
                                 "incus config device add %s %s" % (name, device))
            except TransportError:
                Incus.incus(["delete", "-q", "-f", name], 120)  # a box without its directory is of no use
                raise
        else:
            tr = Incus.start(name)
    # At every command, as at every resume of a run: the cache's address may have changed.
    cache.offer(tr, cfg, log, again=True)
    return tr


def run(tr: Incus, cwd: Path, command: List[str]) -> int:
    """The command in the box, in `cwd`, with this process's input and output. Returns its status."""
    script = "cd %s && exec %s" % (shlex.quote(str(cwd)), " ".join(shlex.quote(word) for word in command))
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
        root, common = where(cwd)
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
        return run(open_box(root, common, cfg, args.memory), cwd, command)
    except (BoxError, TransportError) as e:
        say("box: %s" % e)
        return 1
