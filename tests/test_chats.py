"""The chats held in the desk are metered from Claude Code's transcripts (org/manager.py)."""
import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from org import board, cli, manager, programs  # noqa: E402
from test_programs import Case  # noqa: E402

MILLION = {"input_tokens": 500000, "output_tokens": 0}  # $1.00 of claude-sonnet-5-5 at list price


def stamp(t):
    import datetime

    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


class Chats(Case):
    def setUp(self):
        super().setUp()
        self.t = float(int(self.t))  # a transcript's times are written to the second
        self.home = self.tmp / "home"
        self.folder = manager.chat_folder(self.ledger, self.home)
        self.folder.mkdir(parents=True)

    def say(self, name, message_id, at, entrypoint="cli", session=None, usage=MILLION):
        path = self.folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        line = {"type": "assistant", "timestamp": stamp(at), "entrypoint": entrypoint, "sessionId": session or Path(name).stem,
                "message": {"id": message_id, "model": "claude-sonnet-5-5", "usage": usage}}
        with open(path, "a") as f:
            f.write(json.dumps(line) + "\n")

    def test_a_chat_is_its_transcript_and_those_of_its_forks_and_a_headless_session_is_none(self):
        self.say("aaaa1111.jsonl", "m1", self.t - 3600)
        self.say("aaaa1111.jsonl", "m1", self.t - 3599)  # the same message, written once more for its second block
        self.say("aaaa1111.jsonl", "m2", self.t - 1800)
        self.say("aaaa1111/subagents/agent-1.jsonl", "f1", self.t - 1700, session="aaaa1111")
        self.say("bbbb2222.jsonl", "t1", self.t - 900, entrypoint="sdk-cli")  # a turn: recorded when it ends, with its own cost
        got = manager.chat_sessions(self.ledger, self.home)
        self.assertEqual(sorted(got), ["aaaa1111"])
        row = got["aaaa1111"]
        self.assertEqual((row["cost_usd"], row["messages"], row["model"]), (3.0, 3, "claude-sonnet-5-5"))
        self.assertEqual((round(row["first_at"]), round(row["last_at"])), (round(self.t - 3600), round(self.t - 1700)))
        self.assertAlmostEqual(manager.chat_cost_estimate(self.ledger, self.t - 2000, home=self.home), 2.0)

    def test_a_transcript_that_has_not_changed_is_not_read_again(self):
        self.say("aaaa1111.jsonl", "m1", self.t - 3600)
        manager.chat_sessions(self.ledger, self.home)
        with mock.patch.object(manager, "_chat_messages", side_effect=AssertionError("read again")):
            self.assertEqual(manager.chat_sessions(self.ledger, self.home)["aaaa1111"]["cost_usd"], 1.0)

    def test_each_chat_is_recorded_once_and_again_only_for_what_it_cost_since(self):
        self.say("aaaa1111.jsonl", "m1", self.t - 3600)
        self.assertEqual(manager.record_chats(self.ledger, self.home), 1.0)
        self.assertEqual(manager.record_chats(self.ledger, self.home), 0.0)
        self.say("aaaa1111.jsonl", "m2", self.t - 60)
        self.assertEqual(manager.record_chats(self.ledger, self.home), 1.0)
        lines = [e for e in manager.sessions(self.ledger) if e["kind"] == "chat"]
        self.assertEqual([(e["cost_usd"], e["what"], round(e["at"])) for e in lines],
                         [(1.0, "chat aaaa1111: 1 messages", round(self.t - 3600)), (1.0, "chat aaaa1111: 2 messages", round(self.t - 60))])
        cost = manager.sessions_cost(self.ledger, self.start)
        self.assertEqual((cost["chat"], cost["total"]), (2.0, 0.0), "the headless total leaves the chats out")
        # They are no program's: shown apart, and on the scoreboard.
        used = programs.usage(self.ledger, self.t)
        self.assertEqual((used["unassigned"]["chats_usd"], used["unassigned"]["spent_usd"]), (2.0, 2.0))
        self.assertEqual(sum(p["spent_usd"] for p in used["programs"]), 0.0)
        self.assertIn("- Chats with the manager in this window, on the machine that keeps this ledger: $2.00", board.scoreboard_md(self.ledger, self.t))

    def test_recording_never_raises_and_org_chats_lists_them(self):
        with mock.patch.object(manager, "chat_sessions", side_effect=ValueError("broken")):
            self.assertEqual(manager.record_chats(self.ledger, self.home), 0.0)
        self.say("aaaa1111.jsonl", "m1", self.t - 3600)
        out = io.StringIO()
        with mock.patch.object(manager.Path, "home", lambda: self.home), redirect_stdout(out):
            self.assertEqual(cli.main(["--home", str(self.ledger.root), "chats", "--days", "1"]), 0)
        self.assertRegex(out.getvalue(), r"aaaa1111 .* 1 messages\s+\$1\.00\s+claude-sonnet-5-5")
        self.assertIn("1 chat(s) with a message since", out.getvalue())


if __name__ == "__main__":
    unittest.main()
