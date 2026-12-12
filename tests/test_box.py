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
        ids = self.tmp / "ids"
        ids.write_text("root:%d:1\nroot:%d:1\n" % (os.getuid(), os.getgid()))
        old = (box.INCUS_DIR, box.ID_FILES)
        self.addCleanup(lambda: setattr(box, "INCUS_DIR", old[0]) or setattr(box, "ID_FILES", old[1]))
        box.INCUS_DIR, box.ID_FILES = self.incus_dir, (str(ids), str(ids))
        self.said = []
        # A repository, and a worktree of it that keeps its history in the repository's own directory.
        self.repo, self.tree = self.tmp / "repo", self.tmp / "trees" / "A Task"
        for args in (["init", "-q", str(self.repo)], ["-C", str(self.repo), "commit", "-q", "--allow-empty", "-m", "first"],
                     ["-C", str(self.repo), "worktree", "add", "-q", "-b", "task", str(self.tree)]):
            subprocess.run(["git", "-c", "user.name=a", "-c", "user.email=a@example.test"] + args, check=True, capture_output=True)
        (self.tree / "sub").mkdir()

    def bootstrap(self, login):
        (self.incus_dir / "bootstrap.sh").write_text(BOOTSTRAP % login)

    def open(self, **kw):
        root, common = box.where(self.tree / "sub")
        return box.open_box(root, common, self.ledger.config(), log=self.said.append, **kw)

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
    def test_the_first_command_makes_it_and_the_second_finds_it(self):
        tr = self.open(memory="2GiB")
        name = box.box_name(self.tree)
        self.assertEqual(tr.name, name)
        self.assertRegex(name, r"^box-a-task-[0-9a-f]{8}$")
        copy = self.made("copy")[0]
        self.assertEqual(copy[2:4], [box.template_name(), name])
        self.assertIn("limits.memory=2GiB", copy)
        self.assertIn("raw.idmap=uid %d 0\ngid %d 0" % (os.getuid(), os.getgid()), copy)
        # The working tree and the repository's own directory, each at its own path, and nothing else.
        devices = [c[5:] for c in self.calls() if c[:3] == ["config", "device", "add"]]
        self.assertEqual(devices, [["disk", "source=%s" % self.tree, "path=%s" % self.tree],
                                   ["disk", "source=%s/.git" % self.repo, "path=%s/.git" % self.repo]])
        self.assertEqual(box.listing(), [(name, "Running", str(self.tree)), (box.template_name(), "template", "current")])
        # The command runs where it was given, in the delegated session, and its status comes back.
        (self.box(name) / "home" / "sub").mkdir()
        os.symlink(self.box(name) / "home" / "sub", self.tmp / "there")
        self.assertEqual(box.run(tr, self.tmp / "there", ["sh", "-c", "pwd > seen; exit 7"]), 7)
        self.assertTrue((self.box(name) / "home" / "sub" / "seen").exists())
        self.assertIn("Delegate=cpu memory", [c for c in self.calls() if "systemd-run" in c][-1])
        self.open()
        self.assertEqual(len(self.made("copy")), 1)

    def test_a_stopped_one_is_started_and_rm_deletes_it(self):
        name = self.open().name
        Incus.stop(name)
        self.open()
        self.assertEqual(self.state(name), "running")
        os.chdir(self.tree)
        self.addCleanup(os.chdir, ROOT)
        self.assertEqual(box.main(argparse.Namespace(action="rm"), self.ledger.config()), 0)
        self.assertFalse(self.box(name).exists())

    def test_a_machine_that_does_not_map_this_user_is_told_how(self):
        Path(box.ID_FILES[0]).write_text("root:1000000:1000000000\norg:%d:1\n" % os.getuid())
        with self.assertRaisesRegex(box.BoxError, r"echo root:%d:1 \| sudo tee -a " % os.getuid()):
            self.open()
        self.assertEqual(self.made("copy"), [])

    def test_outside_a_repository_the_directory_itself_is_held(self):
        plain = self.tmp / "plain"
        plain.mkdir()
        self.assertEqual(box.where(plain), (plain, None))
        self.assertEqual(box.where(self.repo), (self.repo, None))


if __name__ == "__main__":
    unittest.main()
