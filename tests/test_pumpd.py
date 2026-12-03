"""The pump as a service (org/pumpd.py): it passes, stamps, survives a pass that raises, and the
dashboard leaves the pumping to it while its stamp is fresh."""
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from org import cli, dash, dispatch, pumpd  # noqa: E402
from org.ledger import Ledger  # noqa: E402


class Served(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ledger = Ledger(Path(self.tmp.name) / "ledger")
        self.ledger.init()

    def test_passes_and_stamps(self):
        calls = []
        with mock.patch.object(dispatch, "pump", lambda ledger, log=None: calls.append("pump") or []), \
                mock.patch("org.sync.sync_all", lambda ledger: calls.append("sync") or []):
            made = pumpd.serve(self.ledger, interval=0, passes=3, clock=lambda: 1000.0)
        self.assertEqual(made, 3)
        self.assertEqual(calls, ["pump", "sync"] * 3)
        rec = json.loads(pumpd.stamp_path(self.ledger).read_text())
        self.assertEqual((rec["at"], rec["pid"], rec["passes"], rec["error"]), (1000.0, os.getpid(), 3, None))

    def test_a_pass_that_raises_does_not_stop_it(self):
        n = {"pump": 0}

        def pump(ledger, log=None):
            n["pump"] += 1
            if n["pump"] == 1:
                raise RuntimeError("a machine did not answer")
            return []

        said = []
        with mock.patch.object(dispatch, "pump", pump), mock.patch("org.sync.sync_all", lambda ledger: []):
            made = pumpd.serve(self.ledger, interval=0, passes=3, log=said.append)
        self.assertEqual((made, n["pump"]), (3, 3))
        # Said once when it went wrong and once when it was well again, not on every pass.
        self.assertEqual(said, ["pump: RuntimeError: a machine did not answer", "pump: ok"])
        self.assertIsNone(pumpd.stamped(self.ledger)["error"])

    def test_stops_when_asked(self):
        stopping = threading.Event()

        def pump(ledger, log=None):
            stopping.set()
            return []

        with mock.patch.object(dispatch, "pump", pump), mock.patch("org.sync.sync_all", lambda ledger: []):
            made = pumpd.serve(self.ledger, interval=3600, stopping=stopping)
        self.assertEqual(made, 1)

    def test_fresh_and_age(self):
        self.assertIsNone(pumpd.age(self.ledger))
        self.assertFalse(pumpd.fresh(self.ledger))
        pumpd.stamp_path(self.ledger).write_text(json.dumps({"at": 1000.0, "pid": 4242, "passes": 1, "error": None}))
        self.assertTrue(pumpd.fresh(self.ledger, now=1000.0 + pumpd.FRESH_S))
        self.assertFalse(pumpd.fresh(self.ledger, now=1000.0 + pumpd.FRESH_S + 1))
        self.assertFalse(pumpd.fresh(self.ledger, now=1001.0, mine=4242), "a stamp of the caller's own is not another service")
        self.assertEqual(pumpd.age(self.ledger, now=900.0), 0.0, "a clock set back is not a negative age")
        pumpd.stamp_path(self.ledger).write_text("{not json")
        self.assertIsNone(pumpd.stamped(self.ledger))

    def test_cli_serve_flag(self):
        args = cli.build_parser().parse_args(["pump", "--serve", "--interval", "2.5"])
        self.assertTrue(args.serve)
        self.assertEqual(args.interval, 2.5)
        self.assertFalse(cli.build_parser().parse_args(["pump"]).serve)


class DashboardDefers(unittest.TestCase):
    """dash._sync_loop pumps only when no pump service has stamped lately."""

    def _one_round(self, stamp):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "ledger")
            ledger.init()
            if stamp is not None:
                pumpd.stamp_path(ledger).write_text(json.dumps(stamp))
            calls = []

            class Server:
                stopping = False
                interval = 0
                sync_error = "unset"
                synced_at = None

            server = Server()
            server.ledger = ledger

            def pump(ledger_):
                calls.append("pump")
                server.stopping = True
                return []

            def sync_all(ledger_):
                calls.append("sync")
                return []

            def no_sleep(_):
                server.stopping = True

            with mock.patch.object(dispatch, "pump", pump), mock.patch.object(dash, "sync_all", sync_all), \
                    mock.patch.object(dash.time, "sleep", no_sleep):
                dash._sync_loop(server)
            return calls, server.sync_error

    def test_pumps_without_a_service(self):
        calls, error = self._one_round(None)
        self.assertEqual(calls, ["pump", "sync"])
        self.assertIsNone(error)

    def test_leaves_it_to_a_fresh_service(self):
        import time

        calls, error = self._one_round({"at": time.time(), "pid": os.getpid() + 1, "passes": 9, "error": None})
        self.assertEqual(calls, [])
        self.assertIsNone(error)

    def test_pumps_again_when_the_service_went_quiet(self):
        import time

        calls, _ = self._one_round({"at": time.time() - pumpd.FRESH_S - 5, "pid": os.getpid() + 1, "passes": 9, "error": None})
        self.assertEqual(calls, ["pump", "sync"])


if __name__ == "__main__":
    unittest.main()
