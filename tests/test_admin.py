"""`org upgrade` and `org upgrade --rollback` (org/admin.py), offline.

Git is real, in a temporary bare repository that stands for the origin and a clone of it that
stands for ~/src/org; `SOURCE` and `SHARE` point into the test's own directory, as does $HOME.
What would touch the machine is stubbed: the container (`admin.Incus`), `incus/up.sh`
(`admin._install`), the suite run in the container (`admin.test_commit`) and `systemctl`.
"""
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from org import admin, dispatch  # noqa: E402
from org.admin import AdminError  # noqa: E402
from org.ledger import Ledger  # noqa: E402
from org.transport import TransportError  # noqa: E402


class Quiet:
    """Collects what an admin function says, so that nothing reaches stdout."""

    def __init__(self):
        self.lines = []

    def __call__(self, message=""):
        self.lines.append(str(message))

    def text(self):
        return "\n".join(self.lines)


class NoTerminal:
    def isatty(self):
        return False


class AdminCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="org-admin-"))
        self.addCleanup(subprocess.run, ["rm", "-rf", str(self.tmp)])
        home = self.tmp / "home"
        home.mkdir()
        env = mock.patch.dict(os.environ, {"HOME": str(home), "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null",
                                           "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "t@example.test",
                                           "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "t@example.test"})
        env.start()
        self.addCleanup(env.stop)
        self.origin = self.tmp / "origin.git"
        self.source = self.tmp / "src-org"
        self.share = self.tmp / "share-org"
        self.share.mkdir()
        for target, value in (("SOURCE", self.source), ("SHARE", self.share)):
            patch = mock.patch.object(admin, target, value)
            patch.start()
            self.addCleanup(patch.stop)

        self.git(self.tmp, "init", "-q", "--bare", "-b", "main", str(self.origin))
        work = self.tmp / "work"
        self.git(self.tmp, "clone", "-q", str(self.origin), str(work))
        self.work = work
        self.first = self.commit("one", "README.md")
        self.second = self.commit("two", "org/admin.py")
        self.git(work, "push", "-q", "origin", "main")
        # A commit that is on a branch of the origin and not on main.
        self.git(work, "checkout", "-q", "-b", "feature")
        self.side = self.commit("side", "side.txt")
        self.git(work, "push", "-q", "origin", "feature")
        self.git(work, "checkout", "-q", "main")
        self.git(self.tmp, "clone", "-q", str(self.origin), str(self.source))
        self.git(self.source, "checkout", "-q", "--detach", self.first)
        self.ledger = Ledger(self.tmp / "ledger")
        self.ledger.init()

    def git(self, cwd, *args):
        p = subprocess.run(["git", "-C", str(cwd)] + list(args), capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout.strip()

    def commit(self, text, name):
        path = self.work / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(text + "\n")
        self.git(self.work, "add", name)
        self.git(self.work, "commit", "-q", "-m", text)
        return self.git(self.work, "rev-parse", "HEAD")

    def head(self):
        return self.git(self.source, "rev-parse", "HEAD")

    def in_use(self, sha):
        release = self.share / "releases" / sha
        release.mkdir(parents=True, exist_ok=True)
        (release / "RELEASE").write_text(sha + "\n")
        link = self.share / "current"
        if link.is_symlink():
            link.unlink()
        os.symlink("releases/" + sha, link)


class Resolve(AdminCase):
    def test_commit_on_the_default_branch_gives_its_full_sha(self):
        sha, branch = admin.resolve(self.second)
        self.assertEqual(sha, self.second)
        self.assertEqual(len(sha), 40)
        self.assertEqual(branch, "origin/main")

    def test_an_abbreviation_and_a_branch_name_give_the_full_sha(self):
        self.assertEqual(admin.resolve(self.second[:10])[0], self.second)
        self.assertEqual(admin.resolve("main")[0], self.second)

    def test_a_commit_only_on_another_branch_is_refused(self):
        with self.assertRaises(AdminError) as cm:
            admin.resolve(self.side)
        self.assertIn("is not on origin/main", str(cm.exception))
        with self.assertRaises(AdminError):
            admin.resolve("feature")

    def test_an_unknown_ref_is_refused(self):
        with self.assertRaises(AdminError) as cm:
            admin.resolve("no-such-ref")
        self.assertIn("no commit named no-such-ref", str(cm.exception))
        with self.assertRaises(AdminError):
            admin.resolve("0" * 40)

    def test_a_missing_checkout_is_refused(self):
        with mock.patch.object(admin, "SOURCE", self.tmp / "nowhere"):
            with self.assertRaises(AdminError) as cm:
                admin.resolve(self.second)
        self.assertIn("is not a checkout", str(cm.exception))

    def test_a_directory_that_is_not_a_repository_is_refused(self):
        plain = self.tmp / "plain"
        plain.mkdir()
        with mock.patch.object(admin, "SOURCE", plain):
            with self.assertRaises(AdminError):
                admin.resolve(self.second)


class Upgrade(AdminCase):
    def setUp(self):
        super().setUp()
        self.in_use(self.first)
        self.log = Quiet()
        self.installed = []
        self.drain_during_install = []

        def install(log=print):
            self.drain_during_install.append(dispatch.draining(self.ledger))
            self.installed.append(self.head())

        patch = mock.patch.object(admin, "_install", side_effect=install)
        self.install = patch.start()
        self.addCleanup(patch.stop)

    def upgrade(self, ref=None, **kw):
        kw.setdefault("yes", True)
        kw.setdefault("skip_tests", True)
        return admin.upgrade(self.ledger, ref or self.second, log=self.log, **kw)

    def test_the_drain_it_took_is_lifted_after_success(self):
        self.assertIsNone(dispatch.draining(self.ledger))
        self.assertEqual(self.upgrade(), 0)
        self.assertIsNone(dispatch.draining(self.ledger))
        self.assertEqual(self.head(), self.second)
        self.assertEqual(self.installed, [self.second])
        # During the install the drain was in force, with the reason that names the commit.
        self.assertEqual(len(self.drain_during_install), 1)
        self.assertIn(self.second[:12], self.drain_during_install[0]["reason"])
        self.assertIn("now running", self.log.text())

    def test_the_drain_is_lifted_when_the_install_raises(self):
        self.install.side_effect = AdminError("up.sh exited 1")
        with self.assertRaises(AdminError):
            self.upgrade()
        self.assertIsNone(dispatch.draining(self.ledger))

    def test_the_drain_is_lifted_when_the_install_is_terminated(self):
        self.install.side_effect = lambda log=print: os.kill(os.getpid(), signal.SIGTERM)
        before = signal.getsignal(signal.SIGTERM)
        with self.assertRaises(SystemExit) as cm:
            self.upgrade()
        self.assertEqual(cm.exception.code, 128 + signal.SIGTERM)
        self.assertIsNone(dispatch.draining(self.ledger))
        self.assertEqual(signal.getsignal(signal.SIGTERM), before)

    def test_a_drain_held_by_someone_else_stays(self):
        dispatch.drain(self.ledger, "maintenance by a person")
        self.assertEqual(self.upgrade(), 0)
        held = dispatch.draining(self.ledger)
        self.assertIsNotNone(held)
        self.assertEqual(held["reason"], "maintenance by a person")
        # ... also when the install fails.
        self.install.side_effect = AdminError("up.sh exited 1")
        with self.assertRaises(AdminError):
            self.upgrade()
        self.assertEqual(dispatch.draining(self.ledger)["reason"], "maintenance by a person")

    def test_failing_tests_leave_no_drain_and_no_checkout_change(self):
        with mock.patch.object(admin, "memory_limit", return_value=None), \
                mock.patch.object(admin, "test_commit", side_effect=AdminError("the tests did not pass")) as tc:
            with self.assertRaises(AdminError) as cm:
                self.upgrade(skip_tests=False)
        self.assertIn("did not pass", str(cm.exception))
        tc.assert_called_once()
        self.assertEqual(tc.call_args[0][0], self.second)
        self.assertIsNone(dispatch.draining(self.ledger))
        self.assertEqual(self.head(), self.first)
        self.install.assert_not_called()

    def test_the_tests_run_before_anything_is_changed(self):
        seen = []

        def tests(sha, base, log, limit):
            seen.append((sha, base, dispatch.draining(self.ledger), self.head()))

        with mock.patch.object(admin, "memory_limit", return_value="2GiB"), mock.patch.object(admin, "test_commit", side_effect=tests):
            self.assertEqual(self.upgrade(skip_tests=False), 0)
        self.assertEqual(seen, [(self.second, "org-base", None, self.first)])

    def test_without_yes_and_without_a_terminal_it_refuses(self):
        with mock.patch.object(sys, "stdin", NoTerminal()):
            with self.assertRaises(AdminError) as cm:
                self.upgrade(yes=False)
        self.assertIn("terminal", str(cm.exception))
        self.assertIsNone(dispatch.draining(self.ledger))
        self.assertEqual(self.head(), self.first)
        self.install.assert_not_called()

    def test_a_person_who_does_not_type_yes_changes_nothing(self):
        with mock.patch.object(sys, "stdin", mock.Mock(isatty=lambda: True)), mock.patch("builtins.input", return_value="no"):
            self.assertEqual(self.upgrade(yes=False), 1)
        self.assertEqual(self.head(), self.first)
        self.install.assert_not_called()

    def test_the_release_in_use_returns_zero_without_draining(self):
        self.in_use(self.second)
        with mock.patch.object(dispatch, "drain", wraps=dispatch.drain) as drained, \
                mock.patch.object(admin, "test_commit") as tc:
            self.assertEqual(self.upgrade(skip_tests=False), 0)
        drained.assert_not_called()
        tc.assert_not_called()
        self.install.assert_not_called()
        self.assertIsNone(dispatch.draining(self.ledger))
        self.assertEqual(self.head(), self.first)
        self.assertIn("that is the release in use", self.log.text())

    def test_a_commit_off_the_default_branch_is_refused_before_anything(self):
        with self.assertRaises(AdminError):
            self.upgrade(self.side)
        self.assertIsNone(dispatch.draining(self.ledger))
        self.assertEqual(self.head(), self.first)

    def test_it_is_shown_what_changed(self):
        self.upgrade()
        text = self.log.text()
        self.assertIn("upgrade to %s" % self.second[:12], text)
        self.assertIn("in use: %s" % self.first, text)
        self.assertIn("org/admin.py", text)


class Rollback(AdminCase):
    def setUp(self):
        super().setUp()
        for name in ("a", "b"):
            (self.share / "releases" / name).mkdir(parents=True)
            (self.share / "releases" / name / "RELEASE").write_text(name + "\n")
        os.symlink("releases/b", self.share / "current")
        os.symlink("releases/a", self.share / "previous")
        self.log = Quiet()

    def links(self):
        return {n: os.readlink(self.share / n) if (self.share / n).is_symlink() else None for n in ("current", "previous")}

    def rollback(self):
        with mock.patch.object(subprocess, "run") as run:
            result = admin.rollback(self.ledger, log=self.log)
        return result, run

    def test_it_swaps_current_and_previous(self):
        result, _ = self.rollback()
        self.assertEqual(result, 0)
        self.assertEqual(self.links(), {"current": "releases/a", "previous": "releases/b"})
        self.assertEqual(admin.current_release(), "a")
        self.assertIn("back on a", self.log.text())
        self.assertEqual(sorted(p.name for p in self.share.iterdir()), ["current", "previous", "releases"])
        # And back again: every release stays on disk.
        self.rollback()
        self.assertEqual(self.links(), {"current": "releases/b", "previous": "releases/a"})

    def test_it_restarts_the_pump_and_the_dashboard(self):
        _, run = self.rollback()
        self.assertEqual(run.call_args_list, [
            mock.call(["systemctl", "--user", "restart", "org-pump.service"], capture_output=True),
            mock.call(["systemctl", "--user", "restart", "org-dash.service"], capture_output=True),
        ])

    def test_it_refuses_when_there_is_no_previous(self):
        (self.share / "previous").unlink()
        with mock.patch.object(subprocess, "run") as run:
            with self.assertRaises(AdminError) as cm:
                admin.rollback(self.ledger, log=self.log)
        self.assertIn("no earlier release", str(cm.exception))
        self.assertEqual(self.links(), {"current": "releases/b", "previous": None})
        run.assert_not_called()

    def test_it_refuses_when_the_previous_release_is_not_on_disk(self):
        (self.share / "previous").unlink()
        os.symlink("releases/gone", self.share / "previous")
        with mock.patch.object(subprocess, "run") as run:
            with self.assertRaises(AdminError) as cm:
                admin.rollback(self.ledger, log=self.log)
        self.assertIn("no longer on disk", str(cm.exception))
        self.assertEqual(self.links(), {"current": "releases/b", "previous": "releases/gone"})
        run.assert_not_called()


class FakeContainer:
    def __init__(self, output, calls):
        self.output = output
        self.calls = calls

    def run(self, script, input=None, timeout=120, check=True):
        self.calls.append(("run", script))
        out = self.output if "unittest" in script else ""
        return subprocess.CompletedProcess(["incus"], 0, stdout=out.encode(), stderr=b"")


class FakeIncus:
    """Stands for admin.Incus: records what is made and deleted, makes nothing."""

    def __init__(self, output, existing=False, create_fails=False):
        self.calls = []
        self.output = output
        self.existing = existing
        self.create_fails = create_fails

    def info(self, name):
        self.calls.append(("info", name))
        return {"status": "Stopped"} if self.existing else None

    def create(self, base, name, config=None):
        self.calls.append(("create", base, name, config))
        if self.create_fails:
            raise TransportError("incus copy failed")
        return FakeContainer(self.output, self.calls)

    def delete(self, name):
        self.calls.append(("delete", name))

    def deleted(self):
        return [c[1] for c in self.calls if c[0] == "delete"]


class TestCommit(AdminCase):
    def run_it(self, output, **kw):
        fake = FakeIncus(output, **{k: kw.pop(k) for k in ("existing", "create_fails") if k in kw})
        log = Quiet()
        with mock.patch.object(admin, "Incus", fake):
            admin.test_commit(self.second, "org-base", log, **kw)
        return fake, log

    def test_output_ending_in_ok_passes_and_the_container_is_deleted(self):
        fake, log = self.run_it("Ran 3 tests in 0.1s\n\nOK")
        name = "org-test-%s" % self.second[:12]
        self.assertEqual(fake.deleted(), [name])
        self.assertEqual(fake.calls[0], ("info", name))
        self.assertEqual(fake.calls[1], ("create", "org-base", name, None))
        self.assertIn("Ran 3 tests", log.text())

    def test_the_memory_limit_is_given_to_the_copy(self):
        fake, _ = self.run_it("Ran 1 test\n\nOK", limit="3GiB")
        self.assertEqual(fake.calls[1][3], {"limits.memory": "3GiB"})

    def test_output_whose_last_line_is_not_ok_raises_and_the_container_is_deleted(self):
        name = "org-test-%s" % self.second[:12]
        for output in ("Ran 3 tests\n\nFAILED (failures=1)", "OK\nsomething else", ""):
            fake = FakeIncus(output)
            with mock.patch.object(admin, "Incus", fake):
                with self.assertRaises(AdminError) as cm:
                    admin.test_commit(self.second, "org-base", Quiet())
            self.assertIn("did not pass", str(cm.exception))
            self.assertEqual(fake.deleted(), [name])

    def test_a_copy_left_by_an_earlier_attempt_is_deleted_first(self):
        fake, _ = self.run_it("Ran 1 test\n\nOK", existing=True)
        self.assertEqual(fake.deleted(), ["org-test-%s" % self.second[:12]] * 2)

    def test_a_copy_that_cannot_be_made_is_still_cleaned_up(self):
        fake = FakeIncus("", create_fails=True)
        with mock.patch.object(admin, "Incus", fake):
            with self.assertRaises(TransportError):
                admin.test_commit(self.second, "org-base", Quiet())
        self.assertEqual(fake.deleted(), ["org-test-%s" % self.second[:12]])


class Changes(AdminCase):
    def test_the_same_commit_is_the_release_in_use(self):
        self.assertEqual(admin.changes(self.second, self.second), "that is the release in use")
        self.assertEqual(admin.changes(self.second + "-dirty-1234", self.second), "that is the release in use")

    def test_the_touchy_list_names_a_changed_admin_py(self):
        text = admin.changes(self.first, self.second)
        self.assertIn("among them, the files that hold the walls and the tokens:", text)
        self.assertIn("  org/admin.py", text)
        self.assertIn("two", text)  # the commit's subject, in the list of commits

    def test_no_touchy_list_when_nothing_touchy_changed(self):
        side = self.git(self.source, "rev-parse", "origin/feature")
        text = admin.changes(self.second, side)
        self.assertNotIn("among them", text)

    def test_an_unknown_old_release_says_so(self):
        for old in ("", "copy-20260101", "0" * 40):
            text = admin.changes(old, self.second)
            self.assertIn("not a commit of this repository", text)
            self.assertIn("nothing to compare with", text)
            self.assertIn(self.second[:12], text)

    def test_going_back_says_so(self):
        self.assertIn("(none: this goes back)", admin.changes(self.second, self.first))


if __name__ == "__main__":
    unittest.main()
