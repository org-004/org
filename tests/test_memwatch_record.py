"""What org makes of the node's memory watcher: its Incus key read with the measurement, `thrashing` in the view,
each kill in `org peek` and `org review`, for a run on this machine and on a remote node."""
from __future__ import annotations

import io
import json
import sys
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from org import cli, status, sync, telemetry  # noqa: E402
from org.transport import Incus, TransportError  # noqa: E402
from org.util import write_json  # noqa: E402
from test_incus_nodes import TWO  # noqa: E402
from test_telemetry import MIB, STATE, Measuring  # noqa: E402

AT = round(time.time() - 120, 1)
KILL = {"at": AT, "action": "killed", "container": "x", "pid": 200040, "name": "python3",
        "cmd": "python3 tools/run_physics.py --all", "rss_bytes": 2200 * MIB, "full_avg60": 70.46, "since": AT - 300,
        "max_events": 1_500_000, "memory_bytes": 6763315200, "limit_bytes": 6763315200}


def key(state="thrashing", events=(KILL,), at=None, **more):
    value = {"v": 1, "at": at or time.time() - 30, "state": state, "full_avg60": 70.46, "peak": 6450 * MIB,
             "limit": 6450 * MIB, "oom_kill": 0, "mode": "kill", "events": list(events)}
    value.update(more)
    return json.dumps(value, separators=(",", ":"))


class Record(Measuring):
    def thrashing_run(self, value=None, remote=None, **rec):
        run_id, name = self.a_run(**rec)
        description = {"expanded_config": {telemetry.MEMWATCH_KEY: value or key()}}
        if remote:
            self.remote_container(remote, name, running=True, state=STATE, **description)
        else:
            self.container(name, running=True, state=STATE, **description)
        mirror = self.ledger.mirror_dir(run_id)
        mirror.mkdir(parents=True, exist_ok=True)
        write_json(mirror / "status.json", {"state": "working", "elapsed_s": 19 * 60, "started_at": time.time() - 147 * 60})
        return run_id, name

    def view(self, run_id):
        return status.run_view(self.ledger, run_id, None)

    def peek(self, run_id):
        out = io.StringIO()
        with mock.patch.object(sync, "sync_run", side_effect=lambda ledger, r: ledger.run(r)), redirect_stdout(out), \
                redirect_stderr(io.StringIO()):
            code = cli.main(["--home", str(self.ledger.root), "peek", run_id])
        self.assertEqual(code, 0)
        return out.getvalue()


class OnThisMachine(Record):
    def test_a_thrashing_unreachable_run_says_thrashing_and_shows_its_kill(self):
        run_id, _ = self.thrashing_run(reachable=False)
        line, rec = self.take(run_id)
        self.assertEqual((line["thrashing"], line["full_avg60"]), (True, 70.46))
        self.assertNotIn("memwatch", line)
        self.assertEqual([(e["action"], e["pid"], e["rss_bytes"]) for e in rec["memwatch"]["events"]], [("killed", 200040, 2200 * MIB)])
        v = self.view(run_id)
        self.assertEqual(v["health"], "thrashing")
        self.assertIn("(thrashing)", status.state_label(v))
        text = self.peek(run_id)
        self.assertIn("memory:    thrashing at its memory limit: full avg60 70.5%", text)
        self.assertRegex(text, r"memory:    \S+ killed python3 \(pid 200040, RSS 2200 MiB\) at full avg60 70.5% after 5m")
        review = "\n".join(status.machine_block(v))
        self.assertIn("  memwatch  ", review)
        self.assertIn("killed python3 (pid 200040, RSS 2200 MiB) at full avg60 70.5%", review)

    def test_the_elapsed_time_of_an_unreachable_run_counts_from_its_start(self):
        run_id, _ = self.thrashing_run(value=key(state="ok", events=()), reachable=False, last_sync_at=time.time() - 2 * 3600)
        self.take(run_id)
        v = self.view(run_id)
        self.assertEqual(v["health"], "unreachable")
        self.assertAlmostEqual(v["elapsed_s"], 147 * 60, delta=30)

    def test_a_stale_thrashing_word_is_not_believed(self):
        run_id, _ = self.thrashing_run(reachable=False)
        _, rec = self.take(run_id)
        rec["memwatch"]["seen_at"] = time.time() - status.MEMWATCH_FRESH_S - 1
        self.ledger.save_run(run_id, rec)
        self.assertEqual(self.view(run_id)["health"], "unreachable")
        # The kill is still on the record.
        self.assertIn("killed python3", self.peek(run_id))

    def test_events_are_kept_across_measurements_once_each(self):
        run_id, name = self.thrashing_run()
        self.take(run_id)
        second = dict(KILL, at=KILL["at"] + 600, pid=200050, name="cc1plus", rss_bytes=900 * MIB)
        self.describe(name, state=STATE, expanded_config={telemetry.MEMWATCH_KEY: key(state="ok", events=[KILL, second])})
        with self.later():
            _, rec = self.take(run_id)
        self.assertEqual([e["pid"] for e in rec["memwatch"]["events"]], [200040, 200050])
        self.assertEqual(rec["memwatch"]["state"], "ok")
        self.assertEqual(self.view(run_id)["health"], "ok")

    def test_when_incus_list_does_not_answer_the_key_alone_is_read(self):
        run_id, name = self.thrashing_run(reachable=False)
        with mock.patch.object(Incus, "info", side_effect=TransportError("incus list timed out after 20s")):
            line, rec = self.take(run_id)
        self.assertTrue(line["thrashing"])
        self.assertIn("the memory watcher's key was read alone", line["note"])
        self.assertIn(["config", "get", name, telemetry.MEMWATCH_KEY], self.calls())
        self.assertEqual(self.view(run_id)["health"], "thrashing")

    def test_a_key_that_is_not_the_watcher_s_is_nothing_and_names_are_cleaned(self):
        run_id, _ = self.thrashing_run(value="not json")
        line, rec = self.take(run_id)
        self.assertIsNone(line["thrashing"])
        self.assertNotIn("memwatch", rec)
        run_id, _ = self.thrashing_run(value=key(events=[dict(KILL, name="\x1b[31mevil\x07")]), run_id="002-other-r1")
        _, rec = self.take(run_id)
        self.assertEqual(rec["memwatch"]["events"][0]["name"], "?[31mevil?")


class OnARemoteNode(Record):
    def setUp(self):
        super().setUp()
        self.configure(nodes=TWO)

    def remote_container(self, remote, name, running=False, **description):
        box = self.root / (".remote-" + remote) / name
        (box / "home").mkdir(parents=True)
        (box / "state").write_text("running\n" if running else "stopped\n")
        (box / "override.json").write_text(json.dumps(description))

    def test_a_remote_run_has_its_peak_and_its_kills_from_the_watcher(self):
        run_id, name = self.thrashing_run(remote="w1", reachable=False)
        rec = self.ledger.run(run_id)
        rec["machine"].update(node="w1", remote="w1")
        self.ledger.save_run(run_id, rec)
        line, rec = self.take(run_id)
        self.assertEqual((line["memory_peak_bytes"], line["memory_limit_bytes"], line["oom_kill"]), (6450 * MIB, 6450 * MIB, 0))
        v = self.view(run_id)
        self.assertEqual(v["health"], "thrashing")
        self.assertNotIn("peak not read", status.machine_line(v))
        self.assertIn("peak 6450 MiB of 6450 MiB", status.machine_line(v))
        self.assertIn("killed python3 (pid 200040", self.peek(run_id))


if __name__ == "__main__":
    unittest.main()
