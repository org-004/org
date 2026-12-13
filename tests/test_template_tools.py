"""An installation's own tools in the template (machines.incus.template), without Incus.

`org up --rebuild-template` is the real incus/up.sh against tests/fake_incus.py, from a copy of this
checkout whose bootstrap.sh is the real one's block for the installation's tools followed by the facts
the real one prints: the rest of the real one installs software and writes /etc as root, and in the
stand-in a container's commands run on this machine. `apt-get` is a stub that keeps its arguments
and has no package called no-such-package.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_incus as base  # noqa: E402  (the module, not its classes: unittest would run those twice)

ROOT = base.ROOT
BOOTSTRAP = ROOT / "incus" / "bootstrap.sh"
TEMPLATE_ENV = ROOT / "incus" / "template_env.py"
# The documented example (README.md, "Tools in the template"): what solar-bay-assembly builds with.
BAZEL = ("curl -fsSL -o /usr/local/bin/bazel https://github.com/bazelbuild/bazelisk/releases/latest/download/"
         "bazelisk-linux-$(dpkg --print-architecture) && chmod 755 /usr/local/bin/bazel")
PACKAGES = ["clang-tidy-18", "xvfb", "libgl1", "libglx-mesa0", "libgl1-mesa-dri", "libxrandr2", "libxinerama1",
            "libxcursor1", "libxi6", "libxext6", "ffmpeg", "mesa-utils"]
APT = """#!/bin/sh
echo "$*" >> "$HOME/apt.log"
for a in "$@"; do [ "$a" != no-such-package ] || { echo "E: Unable to locate package $a" >&2; exit 100; }; done
"""
FACTS = """
say "missing="
say "docker=no"
say "claude=2.0.0 (Claude Code)"
say "login=no"
"""
TOOLS = {
    "id": '#!/bin/sh\ncase "$1" in -u) echo 1000 ;; -un) echo org ;; *) exec /usr/bin/id "$@" ;; esac\n',
    "uname": "#!/bin/sh\necho Linux\n",
    "systemctl": "#!/bin/sh\nexit 1\n",
    "apt-get": APT,
}


def tools_block() -> str:
    """bootstrap.sh's block for the installation's tools, with the lines it needs from the top of the file."""
    text = BOOTSTRAP.read_text()
    m = re.search(r"^# ---- the installation's own tools.*?^# ---- end of the installation's own tools\n", text, re.S | re.M)
    assert m, "the block for the installation's tools was not found in bootstrap.sh"
    head = "\n".join(line for line in text.splitlines() if line.startswith(("set -u", "say()", "note()"))) + "\n"
    return head + m.group(0)


def env_of(setting):
    """What template_env.py prints for a setting as `org config get` prints it, and its exit status."""
    p = subprocess.run([sys.executable, str(TEMPLATE_ENV)], input=json.dumps(setting, indent=2) if setting is not None else "",
                       capture_output=True, text=True)
    return p.returncode, p.stdout, p.stderr


class TheSetting(unittest.TestCase):
    def test_nothing_configured_writes_nothing(self):
        for setting in (None, {}, {"packages": [], "setup": []}):
            self.assertEqual(env_of(setting), (0, "", ""), setting)

    def test_packages_and_commands_are_shell_that_gives_them_back(self):
        code, out, err = env_of({"packages": PACKAGES, "setup": [BAZEL, "echo 'it''s' > /tmp/x"]})
        self.assertEqual(code, 0, err)
        p = subprocess.run(["sh", "-c", out + 'printf "%s|%s" "$ORG_TEMPLATE_PACKAGES" "$ORG_TEMPLATE_SETUP"'],
                           capture_output=True, text=True)
        self.assertEqual(p.stdout, " ".join(PACKAGES) + "|" + BAZEL + "\necho 'it''s' > /tmp/x")
        self.assertNotIn("dpkg --print-architecture)", p.stderr, "nothing in a command runs when it is written")

    def test_a_setting_of_the_wrong_shape_is_refused_by_name(self):
        for setting, says in ((["xvfb"], "must be an object"),
                              ({"packages": "xvfb"}, "machines.incus.template.packages must be a list"),
                              ({"packages": ["xvfb; rm -rf /"]}, '"xvfb; rm -rf /" is not a Debian package'),
                              ({"packages": ["Xvfb"]}, '"Xvfb" is not a Debian package'),
                              ({"setup": ["true\nrm -rf /"]}, "is not one line of shell"),
                              ({"setup": [3]}, "machines.incus.template.setup must be a list"),
                              ({"pakages": ["xvfb"]}, "`pakages`")):
            code, out, err = env_of(setting)
            self.assertEqual((code, out), (1, ""), setting)
            self.assertIn(says, err)

    def test_pinned_packages_are_names(self):
        self.assertEqual(env_of({"packages": ["clang-tidy-18:arm64", "ffmpeg=7:7.1.1-1", "xvfb/trixie"]})[0], 0)

    def test_an_entry_may_say_why_it_is_there_and_installs_as_the_plain_one_does(self):
        noted = {"packages": ["xvfb", {"name": "ffmpeg", "for": "a/b", "why": "films"}],
                 "setup": [{"run": "true", "for": "a/b", "why": "nothing", "ci": False}, "echo 2"]}
        self.assertEqual(env_of(noted), env_of({"packages": ["xvfb", "ffmpeg"], "setup": ["true", "echo 2"]}))
        self.assertEqual(env_of(noted)[0], 0)
        for setting, says in (({"packages": [{"name": "xvfb", "because": "x"}]}, "is not {\"name\": ...}"),
                              ({"packages": [{"run": "true"}]}, "is not {\"name\": ...}"),
                              ({"setup": [{"name": "xvfb"}]}, "is not {\"run\": ...}"),
                              ({"packages": [{"name": "xvfb", "ci": "no"}]}, "`ci` is true or false"),
                              ({"packages": [{"name": "xvfb; rm -rf /", "why": "x"}]}, "is not a Debian package"),
                              ({"setup": [{"run": "true\nrm -rf /"}]}, "is not one line of shell")):
            code, out, err = env_of(setting)
            self.assertEqual((code, out), (1, ""), setting)
            self.assertIn(says, err)

    def test_the_word_default_is_the_list_this_repository_keeps(self):
        kept = json.loads((ROOT / "incus" / "template.json").read_text())
        code, out, err = env_of("default")
        self.assertEqual(code, 0, err)
        self.assertEqual(out, env_of(kept)[1])
        self.assertIn("ORG_TEMPLATE_PACKAGES='clang-tidy-18 ", out)

    def test_the_kept_list_says_of_every_entry_what_it_is_for_and_pins_what_it_downloads(self):
        kept = json.loads((ROOT / "incus" / "template.json").read_text())
        self.assertEqual([e["name"] for e in kept["packages"]], PACKAGES, "what the README's example installs")
        for entry in kept["packages"] + kept["setup"]:
            self.assertTrue(entry.get("for") and entry.get("why"), entry)
        bazel = kept["setup"][0]["run"]
        self.assertIn("releases/download/v", bazel)
        self.assertNotIn("releases/latest", bazel)
        self.assertIn("sha256sum -c", bazel)
        buildifier = kept["setup"][1]["run"]
        self.assertIn("buildtools/releases/download/v", buildifier)
        self.assertIn("sha256sum -c", buildifier)
        # What a project's CI leaves out: the editor's formatter, and what seeds a template's Bazel cache.
        self.assertEqual([e.get("ci", True) for e in kept["setup"]], [True, False, False, False, False])


class RebuildTemplate(base.IncusCase):
    def up(self, *args):
        """`org up` as its user runs it, from a copy of this checkout whose bootstrap.sh is the tools' block and the facts."""
        scratch, tools = self.tmp / "checkout", self.tmp / "tools"
        for part in ("org", "bin", "incus", "tests"):
            shutil.copytree(ROOT / part, scratch / part, ignore=shutil.ignore_patterns("__pycache__"))
        (scratch / "incus" / "bootstrap.sh").write_text(tools_block() + FACTS)
        tools.mkdir()
        for tool, text in TOOLS.items():
            (tools / tool).write_text(text)
            (tools / tool).chmod(0o755)
        # What the template's shell was given on its stdin, kept as it was given.
        self.given = self.tmp / "given.sh"
        (tools / "incus").write_text('#!/bin/sh\ncase "$*" in *" sh -s") tee "%s" | "%s" "$@"; exit $? ;; esac\nexec "%s" "$@"\n'
                                     % (self.given, self.bindir / "incus", self.bindir / "incus"))
        (tools / "incus").chmod(0o755)
        env = dict(os.environ, PATH=str(tools) + os.pathsep + os.environ["PATH"], ORG_HOME=str(self.ledger.root))
        return subprocess.run(["bash", str(scratch / "incus" / "up.sh")] + list(args), cwd=str(scratch), env=env,
                              capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=120)

    def base_now(self):
        return json.loads(self.ledger.config_path.read_text())["machines"]["incus"].get("base")

    def built(self):
        made = [c[3] for c in self.calls() if c[:3] == ["init", "-q", "images:debian/13"] and c[3].startswith("org-base-")]
        self.assertEqual(len(made), 1, self.calls())
        return made[0]

    def apt_log(self, name):
        log = self.box(name) / "home" / "apt.log"
        return log.read_text().splitlines() if log.exists() else []

    def test_nothing_configured_builds_the_template_as_before(self):
        self.configure(cache={"enabled": False})
        p = self.up("--rebuild-template")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        new = self.built()
        self.assertIn("template: %s ready" % new, p.stdout)
        self.assertEqual(self.given.read_text(), (self.tmp / "checkout" / "incus" / "bootstrap.sh").read_text(),
                         "the template's shell is given bootstrap.sh and nothing else")
        self.assertEqual(self.apt_log(new), [])
        self.assertEqual(self.base_now(), new)

    def test_configured_packages_and_commands_are_installed_in_the_new_template(self):
        self.configure(cache={"enabled": False},
                       template={"packages": ["clang-tidy-18", "xvfb"], "setup": ['echo made > "$HOME/made"', "touch \"$HOME/second\""]})
        p = self.up("--rebuild-template")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        new = self.built()
        self.assertTrue(self.given.read_text().startswith("# From machines.incus.template"))
        self.assertEqual(self.apt_log(new), ["update -qq", "install -y -qq clang-tidy-18 xvfb"])
        self.assertEqual((self.box(new) / "home" / "made").read_text(), "made\n")
        self.assertTrue((self.box(new) / "home" / "second").exists())
        self.assertEqual(self.base_now(), new, "engineers are copies of the new template")

    def test_a_package_that_does_not_exist_fails_the_build_with_its_name(self):
        self.configure(cache={"enabled": False}, template={"packages": ["xvfb", "no-such-package", "ffmpeg"]})
        p = self.up("--rebuild-template")
        self.assertNotEqual(p.returncode, 0, p.stdout)
        new = self.built()
        self.assertIn("template: %s is not used: these from machines.incus.template did not finish:\n  package no-such-package\n" % new,
                      p.stderr)
        self.assertNotIn("package xvfb", p.stderr.split("is not used")[1])
        self.assertNotIn("ffmpeg", p.stderr.split("is not used")[1])
        # All at once, then one at a time to find which.
        self.assertEqual(self.apt_log(new), ["update -qq", "install -y -qq xvfb no-such-package ffmpeg", "install -y -qq xvfb",
                                             "install -y -qq no-such-package", "install -y -qq ffmpeg"])
        self.assertNotIn("ready", p.stdout)
        self.assertIsNone(self.base_now(), "engineers are not switched to a template without it")

    def test_a_command_that_fails_fails_the_build_with_the_command(self):
        self.configure(cache={"enabled": False}, template={"setup": ["false", "echo after > \"$HOME/after\"", "exit 7"]})
        p = self.up("--rebuild-template")
        self.assertNotEqual(p.returncode, 0, p.stdout)
        new = self.built()
        self.assertIn("did not finish:\n  command false\n  command exit 7", p.stderr)
        self.assertTrue((self.box(new) / "home" / "after").exists(), "the commands after one that failed still run")
        self.assertIsNone(self.base_now())

    def relayed(self):
        return [c for c in self.calls() if c[0] == "copy" and "relay" in c]

    def remote_box(self, remote, name):
        return self.root / (".remote-" + remote) / name

    def test_a_new_template_is_copied_to_each_node_that_answers_and_one_that_does_not_is_named(self):
        self.configure(cache={"enabled": False},
                       nodes={"vm": {"slots": 1}, "w1": {"remote": "w1", "slots": 1, "memory_total": "8GiB"},
                              "w2": {"remote": "w2", "slots": 1, "memory_total": "8GiB",
                                     "power": {"start": ["false"], "stop": ["false"], "idle_stop_min": 20}}})
        os.environ["FAKE_INCUS_DOWN"] = "w2"  # stopped: it does not answer
        p = self.up("--rebuild-template")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        new = self.built()
        self.assertEqual(self.relayed(), [["copy", "-q", new, "w1:" + new, "--mode", "relay"]], "one copy, to the node that answers")
        self.assertTrue((self.remote_box("w1", new) / "home").is_dir())
        self.assertEqual((self.remote_box("w1", new) / "state").read_text().strip(), "stopped", "a template stays stopped there too")
        self.assertFalse(self.remote_box("w2", new).exists())
        self.assertIn("template: skipped node w2 (remote w2): it does not answer (stopped or unreachable); "
                      "its first run copies %s there\n" % new, p.stdout)
        self.assertIn("template: %s is on this machine and on node(s) w1; skipped, not answering: w2\n" % new, p.stdout)
        # Nothing was asked of w2 but whether it answers: it is not started for this.
        self.assertEqual([c[0] for c in self.calls() if any(w.startswith("w2:") for w in c)][:1], ["list"])
        self.assertFalse([c for c in self.calls() if c[0] == "start" and any(w.startswith("w2:") for w in c)])
        self.assertEqual(self.base_now(), new)
        self.assertLess(p.stdout.index("template: copying %s to node w1" % new), p.stdout.index("template: engineers are now copies of %s" % new),
                        "copied before engineers are switched to it")

    def test_a_copy_that_fails_is_said_and_the_new_template_is_still_used(self):
        self.configure(cache={"enabled": False}, nodes={"vm": {"slots": 1}, "w1": {"remote": "w1", "slots": 1, "memory_total": "8GiB"}})
        os.environ["FAKE_INCUS_COPY_FAILS"] = "w1"
        p = self.up("--rebuild-template")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        new = self.built()
        self.assertEqual(len(self.relayed()), 1)
        self.assertIn("template: the copy to node w1 failed (above); its first run copies %s there" % new, p.stdout)
        self.assertIn("template: %s is on this machine; copy failed: w1\n" % new, p.stdout)
        self.assertFalse(self.remote_box("w1", new).exists())
        self.assertEqual(self.base_now(), new)

    def test_without_nodes_nothing_is_copied(self):
        self.configure(cache={"enabled": False})
        p = self.up("--rebuild-template")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.relayed(), [])
        self.assertNotIn("is on this machine", p.stdout)

    def test_a_setting_of_the_wrong_shape_is_refused_before_anything_is_built(self):
        self.configure(cache={"enabled": False}, template={"packages": ["xvfb; rm -rf /"]})
        p = self.up("--rebuild-template")
        self.assertNotEqual(p.returncode, 0, p.stdout)
        self.assertIn('"xvfb; rm -rf /" is not a Debian package', p.stderr)
        self.assertEqual([c for c in self.calls() if c[0] in ("init", "exec")], [])


class TheDocumentedExample(unittest.TestCase):
    def test_the_readme_example_is_the_list_tests_use_and_is_accepted(self):
        text = (ROOT / "README.md").read_text()
        m = re.search(r'```json\n(\{\n  "machines": \{\n    "incus": \{\n      "template": .*?)\n```', text, re.S)
        self.assertTrue(m, "README.md's example of machines.incus.template was not found")
        setting = json.loads(m.group(1))["machines"]["incus"]["template"]
        self.assertEqual(setting, {"packages": PACKAGES, "setup": [BAZEL]})
        self.assertEqual(env_of(setting)[0], 0)


if __name__ == "__main__":
    unittest.main()
