"""The ledger's listings (`run_ids`, `runs_for`, `approved_ids`, `draft_ids`, `spec_ids`,
`resolve_spec`) are kept between calls and listed again only when they can have changed (run 456:
listing them hundreds of times a pass was most of the pump's half core on org-main).

What makes a listing be read again, each pinned here: the directory's mtime moving (an entry made,
removed or renamed); a listing made within RACY_S of the directory's last change (not kept); an
entry that lacked its marker (run.json, meta.json) gaining it, which does not move the directory's
mtime. A run's record is never kept: a change to it is seen by the next call, so by the next pass."""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from org import graph, ledger as ledger_mod  # noqa: E402
from org.ledger import Ledger  # noqa: E402
from org.util import write_json, write_text  # noqa: E402

OLD = time.time() - 3600


def age(*paths, when=OLD):
    """Date each path in the past, as a ledger at rest is."""
    for p in paths:
        os.utime(p, (when, when))


class Listings(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        ledger_mod._LISTINGS.clear()
        ledger_mod._DERIVED.clear()
        self.ledger = Ledger(Path(self.tmp.name) / "ledger")
        self.ledger.init()
        for spec_id in ("001-first", "002-second"):
            self.approve(spec_id)
            self.add_run(spec_id + "-r1", spec_id, "done")
        self.settle()

    def approve(self, spec_id, version=1):
        write_json(self.ledger.spec_dir(spec_id) / "meta.json", {"id": spec_id, "version": version, "header": {}})

    def add_run(self, run_id, spec_id, state):
        self.ledger.save_run(run_id, {"run_id": run_id, "spec_id": spec_id, "spec_version": 1, "state": state})

    def settle(self, when=None):
        """Date the listed directories in the past: a moment of their own each time, as each change
        moves a directory's mtime (setting back the very same mtime would hide a change)."""
        when = time.time() - 3600 if when is None else when
        age(self.ledger.runs, self.ledger.specs, self.ledger.drafts, when=when)

    def keep_mtime(self, directory):
        """Put back the mtime `directory` has now, after what the caller writes inside its entries."""
        st = os.stat(directory)
        return lambda: os.utime(directory, ns=(st.st_atime_ns, st.st_mtime_ns))

    def scans(self):
        """Counts the directory listings made from here on."""
        made = []
        real = os.scandir

        def counting(path):
            made.append(str(path))
            return real(path)

        patcher = mock.patch.object(ledger_mod.os, "scandir", counting)
        patcher.start()
        self.addCleanup(patcher.stop)
        return made

    def test_a_listing_at_rest_is_read_once(self):
        self.assertEqual(self.ledger.run_ids(), ["001-first-r1", "002-second-r1"])
        self.assertEqual(self.ledger.spec_ids(), ["001-first", "002-second"])
        made = self.scans()
        for _ in range(5):
            self.ledger.run_ids()
            self.ledger.runs_for("001-first")
            self.ledger.spec_ids()
            self.ledger.resolve_spec("2")
            Ledger(self.ledger.root).run_ids()  # shared by every Ledger of the same directory
        self.assertEqual(made, [], "nothing was listed again")

    def test_a_new_run_is_seen_by_the_next_call(self):
        self.assertEqual(self.ledger.runs_for("001-first"), ["001-first-r1"])
        self.add_run("001-first-r2", "001-first", "queued")  # moves runs/'s mtime to now
        self.assertEqual(self.ledger.runs_for("001-first"), ["001-first-r1", "001-first-r2"])
        self.assertEqual(self.ledger.next_run_id("001-first"), "001-first-r3")
        # And when the clock had given the directory an mtime that is old but different, the same.
        self.add_run("002-second-r2", "002-second", "queued")
        self.settle(OLD + 10)
        self.assertIn("002-second-r2", self.ledger.run_ids())

    def test_a_run_directory_that_gains_its_record_is_seen_although_the_directory_did_not_move(self):
        self.ledger.run_dir("003-third-r1").mkdir()  # as `run_lock` makes it, before any record
        self.settle()
        self.assertNotIn("003-third-r1", self.ledger.run_ids())
        put_back = self.keep_mtime(self.ledger.runs)
        self.add_run("003-third-r1", "003-third", "queued")
        put_back()  # runs/ itself is as it was
        self.assertIn("003-third-r1", self.ledger.run_ids())
        self.assertEqual(self.ledger.runs_for("003-third"), ["003-third-r1"])

    def test_a_listing_made_just_after_a_change_is_not_kept(self):
        self.settle(time.time())  # changed this instant: a second change in the same tick would not move the mtime
        self.ledger.run_ids()
        made = self.scans()
        self.ledger.run_ids()
        self.assertEqual(len(made), 1, "listed again")

    def test_a_removed_run_or_ledger_is_seen(self):
        self.ledger.run_ids()
        for name in os.listdir(self.ledger.run_dir("002-second-r1")):
            os.remove(self.ledger.run_dir("002-second-r1") / name)
        os.rmdir(self.ledger.run_dir("002-second-r1"))
        self.assertEqual(self.ledger.run_ids(), ["001-first-r1"])
        self.assertEqual(Ledger(Path(self.tmp.name) / "none").run_ids(), [])

    def test_a_change_to_a_runs_record_is_seen_by_the_next_call(self):
        queued = lambda: [r for r in self.ledger.run_ids() if self.ledger.run(r).get("state") == "queued"]  # noqa: E731
        self.assertEqual(queued(), [])
        rec = self.ledger.run("002-second-r1")
        rec["state"] = "queued"
        put_back = self.keep_mtime(self.ledger.runs)
        self.ledger.save_run("002-second-r1", rec)
        put_back()  # a record rewritten in place does not move runs/
        self.assertEqual(queued(), ["002-second-r1"])

    def test_specs_new_approved_or_drafted_are_seen_and_resolved(self):
        self.assertEqual(self.ledger.spec_ids(), ["001-first", "002-second"])
        with self.assertRaises(LookupError):
            self.ledger.resolve_spec("3")
        write_text(self.ledger.draft_path("003-third"), "---\ntitle: t\n---\n")
        self.assertEqual(self.ledger.resolve_spec("3"), "003-third")
        self.assertEqual(self.ledger.draft_ids(), ["003-third"])
        # Approved: the spec's directory is made, then its meta.json, which does not move specs/.
        self.ledger.spec_dir("004-fourth").mkdir()
        self.settle()
        self.assertNotIn("004-fourth", self.ledger.approved_ids())
        put_back = self.keep_mtime(self.ledger.specs)
        self.approve("004-fourth")
        put_back()
        self.assertEqual(self.ledger.approved_ids(), ["001-first", "002-second", "004-fourth"])
        self.assertEqual(self.ledger.resolve_spec("004"), "004-fourth")
        self.assertEqual(self.ledger.next_seq(), 5)
        os.remove(self.ledger.draft_path("003-third"))
        self.assertEqual(self.ledger.spec_ids(), ["001-first", "002-second", "004-fourth"])

    def test_a_new_version_changes_the_current_run_on_the_next_call(self):
        self.assertEqual(graph.current_run(self.ledger, "001-first"), "001-first-r1")
        self.approve("001-first", version=2)  # meta.json rewritten: read again on every call
        self.assertIsNone(graph.current_run(self.ledger, "001-first"))

    def test_what_a_caller_gets_is_its_own(self):
        ids = self.ledger.run_ids()
        ids.pop()
        self.ledger.runs_for("001-first").append("x")
        self.ledger.spec_ids().clear()
        self.assertEqual(self.ledger.run_ids(), ["001-first-r1", "002-second-r1"])
        self.assertEqual(self.ledger.runs_for("001-first"), ["001-first-r1"])
        self.assertEqual(self.ledger.spec_ids(), ["001-first", "002-second"])


if __name__ == "__main__":
    unittest.main()
