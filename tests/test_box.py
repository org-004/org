"""The build box (org/box.py, incus/template.sh), against the simulated `incus`.

Everything here reaches only tests/fake_incus.py. The template is built by the real
incus/template.sh from a copy of incus/ whose bootstrap.sh only says what the real one says,
because the real one installs software as root and a "container's" commands run on this machine.
"""
import argparse
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_incus as base  # noqa: E402  (the module, not its classes: unittest would run those twice)
from org import box  # noqa: E402
from org.transport import Incus  # noqa: E402

ROOT = base.ROOT
BOOTSTRAP = 'echo "$ORG_TEMPLATE_PACKAGES" > "$HOME/was-given"\necho missing=\necho docker=no\necho "claude=2.0.0 (Claude Code)"\necho login=%s\n'


class BoxCase(base.IncusCase):
    def setUp(self):
        super().setUp()
        self.incus_dir = self.tmp / "incus-files"
        shutil.copytree(ROOT / "incus", self.incus_dir, ignore=shutil.ignore_patterns("__pycache__"))
        self.bootstrap("no")
        (self.incus_dir / "template.json").write_text('{"packages": ["clang-tidy-18"]}')
        old = (box.INCUS_DIR, box.INSIDE)
        self.addCleanup(lambda: setattr(box, "INCUS_DIR", old[0]) or setattr(box, "INSIDE", old[1]))
        # A "container's" commands run on this machine, so its copy of a tree is given a place of its own.
        box.INCUS_DIR, box.INSIDE = self.incus_dir, str(self.tmp / "inside")
        self.said = []
        # A repository, and a worktree of it on a branch of its own with one commit more.
        self.repo, self.tree = self.tmp / "repo", self.tmp / "trees" / "A Task"
        self.git("init", "-q", "-b", "main", str(self.repo), at=self.tmp)
        (self.repo / ".gitignore").write_text("out/\n")
        self.commit("first", at=self.repo)
        self.git("remote", "add", "origin", "https://example.test/repo.git", at=self.repo)
        self.git("worktree", "add", "-q", "-b", "task", str(self.tree), at=self.repo)
        (self.tree / "sub").mkdir()
        (self.tree / "sub" / "kept").write_text("committed\n")
        self.commit("second")
        self.there = Path(box.INSIDE + str(self.tree))  # the box's copy

    def git(self, *args, at=None):
        p = subprocess.run(["git", "-C", str(at or self.tree), "-c", "user.name=a", "-c", "user.email=a@example.test"] + list(args),
                           check=True, capture_output=True, text=True)
        return p.stdout.strip()

    def commit(self, message, at=None):
        self.git("add", "-A", at=at)
        self.git("commit", "-q", "-m", message, at=at)

    def bootstrap(self, login):
        (self.incus_dir / "bootstrap.sh").write_text(BOOTSTRAP % login)

    def open(self, **kw):
        return box.open_box(box.tree_of(self.tree / "sub"), self.ledger.config(), log=self.said.append, **kw)

    def made(self, what):
        return [c for c in self.calls() if c[:1] == [what]]


class TheTemplate(BoxCase):
    def test_it_is_named_after_its_files_and_built_once_with_the_tools(self):
        name = box.template(self.ledger.config(), self.said.append)
        self.assertRegex(name, r"^org-box-[0-9a-f]{12}$")
        self.assertEqual(self.state(name), "stopped")
        self.assertEqual((self.box(name) / "home" / "was-given").read_text().strip(), "clang-tidy-18")
        self.assertEqual(box.template(self.ledger.config(), self.said.append), name)
        self.assertEqual(len(self.made("init")), 1, "the second ask finds the template and builds nothing")
        (self.incus_dir / "template.json").write_text('{"packages": ["xvfb"]}')
        self.assertNotEqual(box.template(self.ledger.config(), self.said.append), name, "other tools are another template")

    def test_one_that_was_not_built_to_its_end_is_never_copied(self):
        self.bootstrap("yes")
        with self.assertRaises(box.BoxError):
            box.template(self.ledger.config(), self.said.append)
        left = [c[3] for c in self.made("init")][0]
        # Mending bootstrap.sh would be another name, so the name is held: the same files, built again.
        self.bootstrap("no")
        self.assertTrue(self.box(left).exists(), "left for a look")
        old, box.template_name = box.template_name, lambda: left
        self.addCleanup(setattr, box, "template_name", old)
        self.assertEqual(box.template(self.ledger.config(), self.said.append), left)
        self.assertIn(["delete", "-q", "-f", left], self.calls())
        self.assertEqual(len(self.made("init")), 2)

    def test_a_name_under_the_engineers_prefix_is_refused(self):
        self.configure(prefix="org-")
        with self.assertRaisesRegex(box.BoxError, "engineers' prefix"):
            box.template(self.ledger.config(), self.said.append)


class ABox(BoxCase):
    def test_the_first_command_makes_it_with_a_copy_of_the_tree_and_the_second_finds_it(self):
        tr = self.open(memory="2GiB")
        name = box.box_name(self.tree)
        self.assertEqual(tr.name, name)
        self.assertRegex(name, r"^box-a-task-[0-9a-f]{8}$")
        copy = self.made("copy")[0]
        self.assertEqual(copy[2:], [box.template_name(), name, "-c", "limits.memory=2GiB", "-c", "%s=%s" % (box.HOLDS, self.tree)])
        self.assertEqual([c for c in self.calls() if c[:3] == ["config", "device", "add"]], [], "nothing of this machine is mounted")
        self.assertEqual(box.listing(), [(name, "Running", str(self.tree)), (box.template_name(), "template", "current")])
        # The copy is a repository of its own, on the tree's branch, with the other branches beside it.
        self.assertEqual((self.there / "sub" / "kept").read_text(), "committed\n")
        self.assertTrue((self.there / ".git").is_dir())
        self.assertEqual(self.git("status", "--short", "--branch", at=self.there), "## task")
        self.assertEqual(self.git("rev-parse", "main", at=self.there), self.git("rev-parse", "main"))
        # The command runs where it was given, in the delegated session, and its status comes back.
        self.assertEqual(box.run(tr, self.tree / "sub", ["sh", "-c", "pwd > seen; exit 7"]), 7)
        self.assertEqual((self.there / "sub" / "seen").read_text().strip(), str(self.there / "sub"))
        self.assertFalse((self.tree / "sub" / "seen").exists(), "nothing a command writes comes back")
        self.assertIn("Delegate=cpu memory", [c for c in self.calls() if "systemd-run" in c][-1])
        # It is handed the GitHub token as an engineer's container is, and never the Claude one.
        self.assertEqual(sorted(p.name for p in (self.box(name) / "home" / ".run-org").iterdir()), ["github-token"])
        self.assertEqual(box.run(tr, self.tree, ["sh", "-c", 'echo "$GH_TOKEN" > token; git config remote.origin.url >> token']), 0)
        self.assertEqual((self.there / "token").read_text().split(), [base.GITHUB_TOKEN, "https://example.test/repo.git"])
        self.open()
        self.assertEqual(len(self.made("copy")), 1)

    def test_before_every_command_the_copy_is_made_what_the_tree_is_now(self):
        self.open()
        mark = self.there / "sub" / "kept"
        # Since: commits here, a branch elsewhere, and files not committed (changed, new, deleted, ignored).
        (self.tree / "second").write_text("2\n")
        self.commit("third")
        self.git("branch", "other", "main")
        (self.tree / "second").write_text("changed\n")
        (self.tree / "new file").write_text("new\n")
        (self.tree / "sub" / "gone").write_text("x\n")
        self.commit("fourth")
        (self.tree / "out").mkdir()
        (self.tree / "out" / "secret").write_text("ignored here\n")
        (self.tree / "sub" / "gone").unlink()
        (self.tree / "second").write_text("changed again\n")
        objects, status = self.git("count-objects", "-v"), self.git("status", "--porcelain")
        # And in the box: what the last command left, ignored and not.
        (self.there / "left").write_text("by a command\n")
        (self.there / "out").mkdir()
        (self.there / "out" / "built").write_text("kept: git ignores it\n")
        mark.write_text("spoiled by a command\n")
        said = len(self.said)
        self.open()
        self.assertEqual((self.there / "second").read_text(), "changed again\n")
        self.assertEqual((self.there / "new file").read_text(), "new\n")
        self.assertEqual(mark.read_text(), "committed\n")
        self.assertFalse((self.there / "sub" / "gone").exists())
        self.assertFalse((self.there / "left").exists())
        self.assertEqual(sorted(p.name for p in (self.there / "out").iterdir()), ["built"], "ignored files are neither sent nor removed")
        self.assertEqual(self.git("rev-parse", "other", "task", at=self.there), self.git("rev-parse", "other", "task"))
        # Files not committed are a commit on top of the branch there, and the repository here was only read.
        self.assertEqual(self.git("rev-parse", "HEAD^", at=self.there), self.git("rev-parse", "task"))
        self.assertEqual(self.git("status", "--short", at=self.there), "")
        self.assertEqual((self.git("count-objects", "-v"), self.git("status", "--porcelain")), (objects, status))
        self.assertNotIn("copying", " ".join(self.said[said:]), "only what is new is sent")
        # The same tree again changes no file there, and a clean tree is on its branch again.
        seen = (self.there / "second").stat().st_mtime_ns
        self.open()
        self.assertEqual((self.there / "second").stat().st_mtime_ns, seen)
        self.commit("fifth")
        self.open()
        self.assertEqual(self.git("status", "--short", "--branch", at=self.there), "## task")
        self.assertEqual(self.git("rev-parse", "HEAD", at=self.there), self.git("rev-parse", "HEAD"))

    def test_a_stopped_one_is_started_and_rm_deletes_it(self):
        name = self.open().name
        Incus.stop(name)
        self.open()
        self.assertEqual(self.state(name), "running")
        os.chdir(self.tree)
        self.addCleanup(os.chdir, ROOT)
        self.assertEqual(box.main(argparse.Namespace(action="rm"), self.ledger.config()), 0)
        self.assertFalse(self.box(name).exists())

    def test_outside_a_git_working_tree_there_is_nothing_to_copy(self):
        plain = self.tmp / "plain"
        plain.mkdir()
        with self.assertRaisesRegex(box.BoxError, "not in a git working tree"):
            box.tree_of(plain)
        self.assertEqual(box.tree_of(self.repo), self.repo)


if __name__ == "__main__":
    unittest.main()
