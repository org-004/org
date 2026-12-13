"""template_env.py: an installation's own tools for the template, as lines of shell.

`org up` pipes `org config get machines.incus.template` into this and writes what it prints
above incus/bootstrap.sh, which installs them when a template is built:

    {"packages": ["clang-tidy-18", "xvfb"],          apt packages, installed after org's own
     "setup": ["curl -fsSL -o /usr/local/bin/x ..."]} shell commands, run by `sh -ec` in order, as root

An entry of either list may instead be an object that says why it is there, which is how
incus/template.json, the list this repository keeps, is written:

    {"name": "clang-tidy-18", "for": "org-004/solar-bay-assembly", "why": "tools/check.sh runs it"}
    {"run": "curl -fsSL -o /usr/local/bin/x ...", "for": "...", "why": "...", "ci": false}

`for` (the repository that needs it), `why` and `ci` (false: a project's CI, which reads the
same file, leaves it out) are for the reader and for CI: what is installed is `name` or `run`.
The setting may also be the one word "default", which is that file.

It prints `ORG_TEMPLATE_PACKAGES='a b'` and `ORG_TEMPLATE_SETUP='cmd1<newline>cmd2'`, each only
when the list has something in it: nothing configured prints nothing, and the template is built
from bootstrap.sh alone, as before. A setting that is not of that shape is refused here, on
stderr with exit status 1, before anything is built. Python 3.9 and the standard library only.
"""
import json
import os
import re
import shlex
import sys

#: The list this repository keeps, beside this file: what "default" stands for.
DEFAULT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "template.json")
#: What an entry written as an object may say beside what it installs.
NOTES = ("for", "why", "ci")

KEY = "machines.incus.template"
# A Debian package's name, with an architecture, a version or a release if one is pinned. One word
# each: bootstrap.sh splits the list on spaces.
PACKAGE = re.compile(r"[a-z0-9][a-z0-9+.-]*(:[a-z0-9-]+)?(=[A-Za-z0-9.+:~-]+|/[a-z0-9.-]+)?")


def plain(entries, name, what):
    """The entries of one list as the strings to install: an object gives the one under `what`."""
    out = []
    for entry in entries:
        if isinstance(entry, dict):
            unknown = sorted(k for k in entry if k != what and k not in NOTES)
            if unknown or not isinstance(entry.get(what), str):
                raise ValueError("%s.%s: %s is not {\"%s\": ...} with `for`, `why` and `ci` at most"
                                 % (KEY, name, json.dumps(entry), what))
            if not all(isinstance(entry[k], bool if k == "ci" else str) for k in NOTES if k in entry):
                raise ValueError("%s.%s: in %s, `for` and `why` are text and `ci` is true or false" % (KEY, name, json.dumps(entry)))
            entry = entry[what]
        out.append(entry)
    return out


def lines(setting):
    """The shell lines for a setting as config.json holds it (None when it is not set)."""
    if setting == "default":
        with open(DEFAULT) as f:
            setting = json.load(f)
    if setting is None or setting == {}:
        return []
    if not isinstance(setting, dict):
        raise ValueError("%s must be an object with `packages` and `setup`, not %s" % (KEY, json.dumps(setting)))
    unknown = sorted(k for k in setting if k not in ("packages", "setup") and not k.startswith("_"))
    if unknown:
        raise ValueError("%s has %s; it knows only `packages` and `setup`" % (KEY, ", ".join("`%s`" % k for k in unknown)))
    packages, setup = setting.get("packages") or [], setting.get("setup") or []
    for name, value in (("packages", packages), ("setup", setup)):
        if not isinstance(value, list) or not all(isinstance(v, (str, dict)) for v in value):
            raise ValueError("%s.%s must be a list of strings, not %s" % (KEY, name, json.dumps(value)))
    packages, setup = plain(packages, "packages", "name"), plain(setup, "setup", "run")
    for p in packages:
        if not PACKAGE.fullmatch(p):
            raise ValueError("%s.packages: %s is not a Debian package's name" % (KEY, json.dumps(p)))
    for c in setup:
        if not c.strip() or "\n" in c or "\r" in c or "\0" in c:
            raise ValueError("%s.setup: %s is not one line of shell" % (KEY, json.dumps(c)))
    out = []
    if packages:
        out.append("ORG_TEMPLATE_PACKAGES=%s" % shlex.quote(" ".join(packages)))
    if setup:
        out.append("ORG_TEMPLATE_SETUP=%s" % shlex.quote("\n".join(setup)))
    return out


def main(text):
    text = text.strip()
    try:
        out = lines(json.loads(text) if text else None)
    except ValueError as e:
        sys.stderr.write("org: %s\n" % e)
        return 1
    if out:
        sys.stdout.write("# From %s in this installation's config.json, written by `org up`.\n" % KEY)
        sys.stdout.write("".join(line + "\n" for line in out))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.stdin.read()))
