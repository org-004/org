"""`org upgrade` and `org upgrade --rollback` (org/admin.py), offline.

Git is real, in a temporary bare repository that stands for the origin and a clone of it that
stands for ~/src/org; `SOURCE` and `SHARE` point into the test's own directory, as does $HOME.
What would touch the machine is stubbed: the container (`admin.Incus`), `incus/up.sh`
(`admin._install`), the suite run in the container (`admin.test_commit`) and `systemctl`.
"""
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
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

    def test_it_refuses_when_there_is_no_current_link_and_changes_nothing(self):
        # Run 274: os.readlink on the missing link raised a bare FileNotFoundError.
        (self.share / "current").unlink()
        with mock.patch.object(subprocess, "run") as run:
            with self.assertRaises(AdminError) as cm:
                admin.rollback(self.ledger, log=self.log)
        self.assertIn("there is no release in use", str(cm.exception))
        self.assertIn("nothing to go back from", str(cm.exception))
        self.assertEqual(self.links(), {"current": None, "previous": "releases/a"})
        self.assertEqual(sorted(p.name for p in self.share.iterdir()), ["previous", "releases"], "no temporary link was left")
        run.assert_not_called()
        self.assertEqual(self.log.lines, [])

    def test_it_refuses_when_current_is_a_directory_and_changes_nothing(self):
        (self.share / "current").unlink()
        (self.share / "current").mkdir()
        with mock.patch.object(subprocess, "run") as run:
            with self.assertRaises(AdminError):
                admin.rollback(self.ledger, log=self.log)
        self.assertEqual(self.links(), {"current": None, "previous": "releases/a"})
        self.assertTrue((self.share / "current").is_dir())
        run.assert_not_called()


class Reply:
    """What `urllib.request.urlopen` returns: a context manager with a body."""

    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self.body if isinstance(self.body, bytes) else json.dumps(self.body).encode()


def http_error(code):
    return urllib.error.HTTPError("https://api.github.com/x", code, "no", {}, None)


class Repos(unittest.TestCase):
    ROW = {"full_name": "acme/widget", "description": None, "default_branch": "main", "pushed_at": "2026-12-01T00:00:00Z", "archived": 0}

    def repos(self, *answers, owner="acme"):
        """admin.repos against a GitHub that gives each answer in turn: a reply, or an exception to raise."""
        seen = []

        def urlopen(req, timeout=None):
            seen.append((req.full_url, req.get_header("User-agent"), timeout))
            answer = answers[len(seen) - 1]
            if isinstance(answer, BaseException):
                raise answer
            return answer

        with mock.patch.object(admin.urllib.request, "urlopen", urlopen):
            try:
                return admin.repos(owner), seen
            except AdminError as e:
                return e, seen

    def test_an_organizations_public_repositories_are_listed_with_the_fields_the_manager_reads(self):
        got, seen = self.repos(Reply([self.ROW, dict(self.ROW, full_name="acme/old", description="d", archived=True)]))
        self.assertEqual(got, [
            {"name": "acme/widget", "description": "", "default_branch": "main", "pushed_at": "2026-12-01T00:00:00Z", "archived": False},
            {"name": "acme/old", "description": "d", "default_branch": "main", "pushed_at": "2026-12-01T00:00:00Z", "archived": True}])
        self.assertEqual(seen, [("https://api.github.com/orgs/acme/repos?per_page=100&type=public&sort=pushed", "org", 20)])

    def test_a_name_that_is_no_organization_is_tried_as_a_user(self):
        got, seen = self.repos(http_error(404), Reply([self.ROW]))
        self.assertEqual([r["name"] for r in got], ["acme/widget"])
        self.assertEqual([u.split("/repos")[0] for u, _, _ in seen], ["https://api.github.com/orgs/acme", "https://api.github.com/users/acme"])

    def test_a_name_that_is_neither_is_an_admin_error(self):
        got, seen = self.repos(http_error(404), http_error(404))
        self.assertIsInstance(got, AdminError)
        self.assertEqual(str(got), "GitHub has no organization or user named acme")
        self.assertEqual(len(seen), 2)

    def test_another_http_error_is_an_admin_error_that_names_it_and_does_not_try_the_next_kind(self):
        got, seen = self.repos(http_error(403), Reply([self.ROW]))
        self.assertIsInstance(got, AdminError)
        self.assertIn("GitHub answered 403", str(got))
        self.assertEqual(len(seen), 1)

    def test_an_unreachable_github_and_a_body_that_is_not_json_are_admin_errors(self):
        got, _ = self.repos(urllib.error.URLError("no route"))
        self.assertIsInstance(got, AdminError)
        self.assertIn("could not reach GitHub", str(got))
        got, _ = self.repos(Reply(b"<html>"))
        self.assertIsInstance(got, AdminError)
        self.assertIn("could not reach GitHub", str(got))
        got, _ = self.repos(socket.timeout("timed out"))
        self.assertIn("could not reach GitHub", str(got))

    def test_an_answer_that_is_not_a_list_is_no_repositories(self):
        got, _ = self.repos(Reply({"message": "odd"}))
        self.assertEqual(got, [])


class DrainWait(AdminCase):
    """`org drain --wait`: polls (here every 10 ms) until no run holds a machine."""

    def setUp(self):
        super().setUp()
        self.log = Quiet()
        self.syncs = []

    def running(self, run_id="901-live-r1", state="executing"):
        self.ledger.run_dir(run_id).mkdir(parents=True, exist_ok=True)
        self.ledger.save_run(run_id, {"run_id": run_id, "state": state, "final": False, "machine": {"kind": "incus", "name": "x"}})
        return run_id

    def finish(self, run_id):
        rec = self.ledger.run(run_id)
        rec.update(state="done", final=True)
        self.ledger.save_run(run_id, rec)

    def wait(self, sync, **kw):
        kw.setdefault("poll", 0.01)
        with mock.patch("org.sync.sync_all", side_effect=sync):
            started = time.monotonic()
            code = admin.drain(self.ledger, wait=True, reason="upgrade", log=self.log, **kw)
        # A drain that does not see the runs end polls for ever: the bound turns that hang into a failure, and no more.
        self.assertLess(time.monotonic() - started, 120)
        return code

    def test_with_nothing_running_it_drains_at_once(self):
        self.assertEqual(self.wait(lambda ledger: self.syncs.append(1) or []), 0)
        self.assertEqual(len(self.syncs), 1)
        self.assertIn("draining since", self.log.lines[0])
        self.assertEqual(self.log.lines[-1], "drained: no run holds a machine")
        self.assertEqual(dispatch.draining(self.ledger)["reason"], "upgrade", "the drain stays in force: lifting it is the caller's")

    def test_it_waits_while_a_run_holds_a_machine_says_which_once_and_ends_when_it_finishes(self):
        run_id = self.running()

        def sync(ledger):
            self.syncs.append(1)
            if len(self.syncs) == 3:
                self.finish(run_id)
            return []

        self.assertEqual(self.wait(sync), 0)
        self.assertEqual(len(self.syncs), 3)
        self.assertEqual([l for l in self.log.lines if l.startswith("waiting for")], ["waiting for: " + run_id], "said once")
        self.assertEqual(self.log.lines[-1], "drained: no run holds a machine")

    def test_a_queued_run_and_a_finished_one_are_not_waited_for(self):
        self.running("902-q-r1", state="queued")
        self.running("903-d-r1", state="dispatch_failed")
        self.assertEqual(self.wait(lambda ledger: []), 0)

    def test_a_sync_that_raises_does_not_end_the_wait(self):
        run_id = self.running()

        def sync(ledger):
            self.syncs.append(1)
            if len(self.syncs) == 2:
                self.finish(run_id)
            raise TransportError("the machine does not answer")

        self.assertEqual(self.wait(sync), 0)
        self.assertEqual(len(self.syncs), 2)

    def test_a_timeout_returns_one_and_leaves_the_drain_in_force(self):
        run_id = self.running()
        self.assertEqual(self.wait(lambda ledger: [], timeout=0.05), 1)
        self.assertEqual(self.log.lines[-1], "still running after the wait; the drain stays in force")
        self.assertIn("waiting for: " + run_id, self.log.lines)
        self.assertIsNotNone(dispatch.draining(self.ledger))

    def test_a_run_provisioning_for_a_dead_process_is_reaped_so_the_wait_ends(self):
        run_id = self.running(state="provisioning")
        rec = self.ledger.run(run_id)
        rec["provisioner"] = {"pid": 2 ** 22 + 12345, "boot": dispatch._me().get("boot"), "at": 1.0}
        self.ledger.save_run(run_id, rec)
        self.assertTrue(dispatch._gone(rec["provisioner"]))
        with mock.patch.object(dispatch.backends, "get"):
            self.assertEqual(self.wait(lambda ledger: []), 0)
        self.assertEqual(self.ledger.run(run_id)["state"], "dispatch_failed")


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
