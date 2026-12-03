"""The durable store (org/store.py): the ledger's rows copied to a Postgres database with `psql`.

No database is reached here. `psql` is a script of this file's own that writes down what it was
given: its arguments, the PG* variables of its environment, and the script on its standard input.
"""
import io
import json
import os
import stat
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from org import cli, doctor, loop, manager, pumpd, store  # noqa: E402
from org.util import read_json, write_json, write_text  # noqa: E402
from test_programs import HOUR, Case  # noqa: E402

SECRET = "p@ss/w:rd'1"
URL = "postgresql://postgres.abc:p%40ss%2Fw%3Ard%271@db.example.test:6543/postgres"

FAKE_PSQL = """#!/usr/bin/env python3
import json, os, sys
out = os.environ["FAKE_PSQL_OUT"]
n = len([f for f in os.listdir(out) if f.startswith("call-")])
json.dump({"argv": sys.argv[1:], "env": {k: v for k, v in os.environ.items() if k.startswith("PG")}, "sql": sys.stdin.read()},
          open(os.path.join(out, "call-%03d.json" % n), "w"))
fail = os.path.join(out, "fail")
if os.path.exists(fail):
    sys.stderr.write(open(fail).read())
    sys.exit(3)
"""


class StoreCase(Case):
    def setUp(self):
        super().setUp()
        self.bin = self.tmp / "fakebin"
        self.out = self.tmp / "psql-out"
        self.bin.mkdir()
        self.out.mkdir()
        psql = self.bin / "psql"
        psql.write_text(FAKE_PSQL)
        psql.chmod(psql.stat().st_mode | stat.S_IXUSR)
        self.env_path = self.tmp / "supabase.env"
        self.env_path.write_text("# the database\nSUPABASE_URL=https://abc.example.test\nSUPABASE_DB_URL='%s'\n" % URL)
        cfg = self.ledger.config()
        cfg["store"] = {"env_file": str(self.env_path)}
        write_json(self.ledger.config_path, cfg)
        self.old = {k: os.environ.get(k) for k in ("PATH", "FAKE_PSQL_OUT")}
        os.environ["PATH"] = "%s%s%s" % (self.bin, os.pathsep, os.environ.get("PATH", ""))
        os.environ["FAKE_PSQL_OUT"] = str(self.out)
        store._state.update(at=0.0, schema=False, error=None)

    def tearDown(self):
        for k, v in self.old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        super().tearDown()

    def calls(self):
        return [json.loads(p.read_text()) for p in sorted(self.out.glob("call-*.json"))]


class Where(StoreCase):
    def test_the_connection_is_read_from_the_env_file_and_the_password_is_unquoted(self):
        conn = store.connection(self.ledger)
        self.assertEqual((conn["PGHOST"], conn["PGPORT"], conn["PGUSER"], conn["PGDATABASE"], conn["PGSSLMODE"]),
                         ("db.example.test", "6543", "postgres.abc", "postgres", "require"))
        self.assertEqual(conn["PGPASSWORD"], SECRET)
        self.assertTrue(store.on(self.ledger))
        self.assertIsNone(store.problem(self.ledger))

    def test_no_file_is_off_and_not_a_problem(self):
        self.env_path.unlink()
        self.assertFalse(store.on(self.ledger))
        self.assertIsNone(store.problem(self.ledger))
        self.assertIsNone(store.sync_due(self.ledger))
        self.assertEqual(self.calls(), [])
        rows = {r[1]: r for r in doctor.checks(self.ledger)} if hasattr(doctor, "checks") else {}
        if rows:
            self.assertEqual(rows["store"][0], "ok")
            self.assertIn("off", rows["store"][2])

    def test_the_file_beside_the_tokens_is_for_the_ledger_in_the_home_and_no_other(self):
        cfg = self.ledger.config()
        cfg.pop("store")
        write_json(self.ledger.config_path, cfg)
        held = self.tmp / "run-org"
        held.mkdir()
        (held / "supabase.env").write_text("SUPABASE_DB_URL=%s\n" % URL)
        old = {k: os.environ.get(k) for k in ("ORG_SECRETS_DIR", "HOME")}
        self.addCleanup(lambda: [os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v) for k, v in old.items()])
        os.environ["ORG_SECRETS_DIR"] = str(held)
        self.assertEqual(store.env_file(self.ledger), held / "supabase.env")
        self.assertFalse(store.applies(self.ledger))
        self.assertFalse(store.on(self.ledger))
        self.assertIsNone(store.problem(self.ledger))
        self.assertIsNone(store.sync_due(self.ledger, every=0))
        self.assertEqual(self.calls(), [])
        # The same ledger, were it the one in this user's home.
        home = self.tmp / "home"
        home.mkdir()
        (home / ".org").symlink_to(self.ledger.root)
        os.environ["HOME"] = str(home)
        self.assertTrue(store.applies(self.ledger))
        self.assertTrue(store.on(self.ledger))

    def test_a_file_without_the_address_or_a_machine_without_psql_is_a_problem(self):
        self.env_path.write_text("SUPABASE_URL=https://abc.example.test\n")
        self.assertIn("no usable SUPABASE_DB_URL", store.problem(self.ledger))
        self.assertFalse(store.on(self.ledger))
        self.env_path.write_text("SUPABASE_DB_URL=%s\n" % URL)
        os.environ["PATH"] = str(self.tmp / "nowhere")
        self.assertIn("psql is not installed", store.problem(self.ledger))
        self.assertFalse(store.on(self.ledger))


class Literals(unittest.TestCase):
    def test_values_become_literals_of_their_column_s_type(self):
        self.assertEqual(store.lit(None, "text"), "NULL")
        self.assertEqual(store.lit("it's a \\ day; drop table x; --", "text"), "'it''s a \\ day; drop table x; --'")
        self.assertEqual(store.lit("a\x00b", "text"), "'ab'")
        self.assertEqual(store.lit(1700000000.5, "timestamptz"), "to_timestamp(1700000000.5)")
        self.assertEqual(store.lit("yesterday", "timestamptz"), "NULL")
        self.assertEqual(store.lit(3, "double precision"), "3.0")
        self.assertEqual(store.lit(float("nan"), "double precision"), "NULL")
        self.assertEqual(store.lit("3; drop table x", "double precision"), "NULL")
        self.assertEqual(store.lit(True, "integer"), "NULL")
        self.assertEqual(store.lit(4.0, "integer"), "4")
        self.assertEqual(store.lit(8000000000, "bigint"), "8000000000")
        self.assertEqual((store.lit(True, "boolean"), store.lit(False, "boolean"), store.lit("yes", "boolean")), ("true", "false", "NULL"))
        self.assertEqual(store.lit(["a'b", "c"], "text[]"), "ARRAY['a''b', 'c']::text[]")
        self.assertEqual(store.lit([], "text[]"), "ARRAY[]::text[]")
        self.assertEqual(store.lit({"k": "it's"}, "jsonb"), "'{\"k\": \"it''s\"}'::jsonb")

    def test_the_schema_enables_row_level_security_on_every_table_and_grants_nothing(self):
        sql = store.schema_sql()
        for table in store.TABLES:
            self.assertIn("create table if not exists public.%s (" % table, sql)
            self.assertIn("alter table public.%s enable row level security;" % table, sql)
        self.assertNotIn("policy", sql)
        self.assertNotIn("grant", sql)

    def test_an_upsert_names_every_column_and_updates_all_but_the_key(self):
        sql = store.upsert_sql("org_heartbeat", {"machine": "m1", "at": 10, "release": "abc", "ledger": "/l", "loop": "on"})
        self.assertEqual(sql, "insert into public.org_heartbeat (machine, at, release, ledger, loop, updated_at) values "
                              "('m1', to_timestamp(10.0), 'abc', '/l', 'on', now()) on conflict (machine) do update set "
                              "at = excluded.at, release = excluded.release, ledger = excluded.ledger, loop = excluded.loop, updated_at = now();")


class Sync(StoreCase):
    def world(self):
        done = self.run_of("platform", "done", began=self.t - 5 * HOUR, ended=self.t - 3 * HOUR, cost=12.5, expect=30.0)
        write_json(self.ledger.mirror_dir(done) / "status.json", {"state": "done", "cost": {"usd": 12.5, "by_model": {"m": 12.5}}, "elapsed_s": 7200,
                                                                  "result": {"msg": "The checks take 2 s; it's done."}})
        self.run_of("rover-cell", "queued")
        manager.record_session(self.ledger, "review", "m", 0.5, "review of a run", at=self.t - HOUR, program="platform")
        write_text(self.ledger.desk / "programs" / "platform" / "program.md", "# Platform\n\n- **Measure:** minutes to verified checks, now 20\n")
        return done

    def test_the_first_sync_makes_the_tables_and_sends_every_row(self):
        done = self.world()
        got = store.sync(self.ledger, self.t)
        self.assertEqual(got["sent"]["org_runs"], 2)
        self.assertEqual(got["sent"]["org_tasks"], 2)
        self.assertEqual(got["sent"]["org_sessions"], 1)
        self.assertEqual(got["sent"]["org_programs"], len(self.keys()))
        self.assertTrue(got["heartbeat"])
        (call,) = self.calls()
        self.assertEqual(call["argv"], ["--no-psqlrc", "-q", "-v", "ON_ERROR_STOP=1", "--single-transaction", "-f", "-"])
        self.assertEqual(call["env"]["PGPASSWORD"], SECRET)
        self.assertNotIn(SECRET, " ".join(call["argv"]))
        self.assertNotIn(SECRET, call["sql"])
        sql = call["sql"]
        self.assertIn("create table if not exists public.org_runs (", sql)
        self.assertIn("insert into public.org_runs (", sql)
        self.assertIn("'%s'" % done, sql)
        self.assertIn("'The checks take 2 s; it''s done.'", sql)
        self.assertIn("'{\"m\": 12.5}'::jsonb", sql)
        self.assertIn("insert into public.org_heartbeat (", sql)
        self.assertIn("minutes to verified checks, now 20", sql)
        book = read_json(store.book_path(self.ledger))
        self.assertEqual((book["schema"], book["last_ok_at"], book["last_error"]), (store.SCHEMA_VERSION, self.t, None))
        self.assertNotIn(SECRET, json.dumps(book))

    def keys(self):
        from org import programs

        return programs.keys(self.ledger)

    def test_a_second_sync_sends_only_what_changed_and_the_heartbeat_when_due(self):
        done = self.world()
        store.sync(self.ledger, self.t)
        self.assertEqual(store.sync(self.ledger, self.t + 60), {"sent": {}, "heartbeat": False})
        self.assertEqual(len(self.calls()), 1)
        rec = self.ledger.run(done)
        rec["title"] = "A new title"
        self.ledger.save_run(done, rec)
        st = read_json(self.ledger.mirror_dir(done) / "status.json")
        st["title"] = "A new title"
        write_json(self.ledger.mirror_dir(done) / "status.json", st)
        got = store.sync(self.ledger, self.t + 120)
        self.assertEqual(got["sent"].get("org_runs"), 1)
        sql = self.calls()[1]["sql"]
        self.assertNotIn("create table", sql)
        self.assertEqual(sql.count("insert into public.org_runs"), 1)
        self.assertIn("'A new title'", sql)
        # Nothing changed, but ten minutes passed since the last heartbeat: the heartbeat alone.
        got = store.sync(self.ledger, self.t + 120 + store.HEARTBEAT_S)
        self.assertEqual(got, {"sent": {}, "heartbeat": True})
        sql = self.calls()[2]["sql"]
        self.assertEqual(sql.count("insert into"), 1)
        self.assertIn("insert into public.org_heartbeat", sql)

    def test_a_database_that_refuses_keeps_the_rows_for_the_next_pass_and_never_shows_the_password(self):
        self.world()
        (self.out / "fail").write_text("psql: error: connection to server failed for password %s\n" % SECRET)
        with self.assertRaises(store.StoreError) as caught:
            store.sync(self.ledger, self.t)
        self.assertNotIn(SECRET, str(caught.exception))
        self.assertIn("***", str(caught.exception))
        self.assertIsNone(read_json(store.book_path(self.ledger)))
        said = []
        self.assertIsNone(store.sync_due(self.ledger, said.append, every=0))
        self.assertIsNone(store.sync_due(self.ledger, said.append, every=0))
        self.assertEqual(len(said), 1)  # the same failure is said once
        self.assertNotIn(SECRET, said[0])
        book = read_json(store.book_path(self.ledger))
        self.assertIn("StoreError", book["last_error"])
        self.assertNotIn(SECRET, json.dumps(book))
        (self.out / "fail").unlink()
        got = store.sync_due(self.ledger, said.append, every=0)
        self.assertEqual(got["sent"]["org_runs"], 2)
        self.assertEqual(said[-1], "store: writing again")
        self.assertIsNone(read_json(store.book_path(self.ledger))["last_error"])

    def test_the_pump_s_pass_copies_and_a_broken_store_does_not_stop_it(self):
        self.world()
        self.assertIsNone(pumpd.one_pass(self.ledger))
        self.assertEqual(len(self.calls()), 1)
        self.assertIsNone(pumpd.one_pass(self.ledger))  # within the minute: no second copy
        self.assertEqual(len(self.calls()), 1)
        store._state["at"] = 0.0
        (self.out / "fail").write_text("psql: error: no route to host\n")
        self.assertIsNone(pumpd.one_pass(self.ledger))

    def test_turns_of_the_loop_are_rows(self):
        loop.turns_path(self.ledger).parent.mkdir(parents=True, exist_ok=True)
        with open(loop.turns_path(self.ledger), "a", encoding="utf-8") as f:
            f.write(json.dumps({"turn": 7, "program": "platform", "started_at": self.t - 600, "ended_at": self.t - 300, "why": "settled",
                                "outcome": "ok", "cost_usd": 1.25, "model": "m", "answer": {"did": ["Read 090.", "Queued 091."]}}) + "\n")
        found = store.rows(self.ledger, self.t)["org_turns"]
        self.assertEqual(found, [{"turn": 7, "program": "platform", "started_at": self.t - 600, "ended_at": self.t - 300, "why": "settled",
                                  "outcome": "ok", "cost_usd": 1.25, "model": "m", "did": "Read 090. Queued 091.", "reason": None}])


class Appended(StoreCase):
    def files(self):
        run = self.run_of("platform", "executing", began=self.t - HOUR, cost=1.0)
        machine = self.ledger.run_dir(run) / "machine.jsonl"
        events = self.ledger.mirror_dir(run) / "events.jsonl"
        machine.write_text("".join(json.dumps({"at": self.t - 600 + 60 * i, "cpu_s": 1.5 * i, "memory_bytes": 1000 + i, "memory_peak_bytes": 2000,
                                               "memory_limit_bytes": 8000000000, "processes": 5, "oom_kill": 0, "disk_bytes": None}) + "\n"
                                   for i in range(3)) + "not json\n")

        def call(mid, out, parent=None, kind="assistant"):
            return json.dumps({"type": kind, "timestamp": "2026-11-26T12:33:01.200Z", "session_id": "s1", "parent_tool_use_id": parent,
                               "message": {"id": mid, "model": "claude-x", "usage": {
                                   "input_tokens": 2, "output_tokens": out, "cache_read_input_tokens": 300, "cache_creation_input_tokens": 40,
                                   "cache_creation": {"ephemeral_1h_input_tokens": 40}}}}) + "\n"

        events.write_text(call("msg_a", 8) + call("msg_a", 120) + json.dumps({"type": "user", "message": {"content": "x"}}) + "\n"
                          + call("msg_b", 5, parent="toolu_1") + call("msg_c", 1, kind="system"))
        return run, machine, events

    def test_samples_and_calls_are_rows_and_a_request_s_last_line_stands(self):
        run, machine, events = self.files()
        samples = store.sample_rows(run, machine.read_bytes().splitlines(True))
        self.assertEqual([(r["at"], r["cpu_s"], r["memory_bytes"]) for r in samples],
                         [(self.t - 600, 0.0, 1000), (self.t - 540, 1.5, 1001), (self.t - 480, 3.0, 1002)])
        calls = store.call_rows(run, events.read_bytes().splitlines(True))
        self.assertEqual([(r["message_id"], r["subagent"]) for r in calls], [("msg_a", False), ("msg_b", True)])
        self.assertEqual(calls[0], {"run_id": run, "message_id": "msg_a", "at": 1795696381.2, "model": "claude-x", "session_id": "s1",
                                    "subagent": False, "input_tokens": 2, "cache_read_tokens": 300,
                                    "cache_write_tokens": 40, "cache_write_1h_tokens": 40})

    def test_only_what_was_appended_since_the_last_copy_is_sent(self):
        run, machine, events = self.files()
        got = store.sync(self.ledger, self.t)
        self.assertEqual((got["sent"]["org_samples"], got["sent"]["org_calls"]), (3, 2))
        sql = self.calls()[0]["sql"]
        self.assertEqual(sql.count("insert into public.org_samples"), 1)
        self.assertIn("('%s', 'msg_a', to_timestamp(1795696381.2), 'claude-x', 's1', false, 2, 300, 40, 40, now())" % run, sql)
        book = read_json(store.book_path(self.ledger))
        self.assertEqual(book["offsets"], {run + "/machine.jsonl": machine.stat().st_size, run + "/events.jsonl": events.stat().st_size})
        self.assertEqual(store.sync(self.ledger, self.t + 1), {"sent": {}, "heartbeat": False})
        # A line is appended, and half of the next one: the whole line is sent, the half waits.
        with open(machine, "a") as f:
            f.write(json.dumps({"at": self.t, "cpu_s": 9.0, "memory_bytes": 7}) + "\n" + '{"at": 1')
        got = store.sync(self.ledger, self.t + 2)
        self.assertEqual(got["sent"], {"org_samples": 1})
        self.assertTrue(got["heartbeat"])
        self.assertIn("9.0, 7, NULL", self.calls()[1]["sql"])
        self.assertEqual(read_json(store.book_path(self.ledger))["offsets"][run + "/machine.jsonl"], machine.stat().st_size - len('{"at": 1'))

    def test_a_pass_reads_a_bounded_number_of_lines_and_the_next_goes_on_from_there(self):
        run, machine, events = self.files()
        script, moved, counts = store.appended(self.ledger, {}, room=2)
        self.assertEqual((counts, list(moved)), ({"org_samples": 2}, [run + "/machine.jsonl"]))
        script, moved2, counts = store.appended(self.ledger, moved, room=4)
        self.assertEqual(counts, {"org_samples": 1, "org_calls": 1})  # two lines of machine.jsonl (one is not JSON), two of events.jsonl
        self.assertEqual(moved2[run + "/machine.jsonl"], machine.stat().st_size)
        script, moved3, counts = store.appended(self.ledger, dict(moved, **moved2), room=100)
        self.assertEqual(counts, {"org_calls": 1})
        self.assertEqual(moved3, {run + "/events.jsonl": events.stat().st_size})

    def test_a_file_that_became_shorter_is_read_from_its_start(self):
        run, machine, events = self.files()
        lines, after = store._lines_from(machine, machine.stat().st_size + 50, 100)
        self.assertEqual((len(lines), after), (4, machine.stat().st_size))

    def test_many_rows_go_in_statements_of_a_bounded_size(self):
        found = [{"run_id": "r", "at": float(i)} for i in range(store.MANY + 3)]
        made = store.upsert_many_sql("org_samples", found)
        self.assertEqual([m.count("('r', to_timestamp(") for m in made], [store.MANY, 3])
        self.assertTrue(all(m.endswith("updated_at = now();") for m in made))


class Commands(StoreCase):
    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["--home", str(self.ledger.root)] + list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_org_store_says_where_it_stands_and_sync_copies_now(self):
        code, out, _ = self.run_cli("store")
        self.assertEqual(code, 0)
        self.assertIn("The store is on (%s): 0 row(s) copied, last at never." % self.env_path, out)
        code, out, _ = self.run_cli("store", "--sync")
        self.assertEqual(code, 0)
        self.assertIn("Sent: org_programs %d; heartbeat written." % len(store.rows(self.ledger)["org_programs"]), out)
        (self.out / "fail").write_text("psql: error: password authentication failed\n")
        store._state["schema"] = False
        write_json(store.book_path(self.ledger), {})
        code, out, err = self.run_cli("store", "--sync")
        self.assertEqual(code, 1)
        self.assertIn("The database refused: psql: error: password authentication failed", err)
        self.env_path.unlink()
        code, out, err = self.run_cli("store", "--sync")
        self.assertEqual(code, 1)
        self.assertIn("The store is off", err)
        code, out, _ = self.run_cli("store")
        self.assertIn("The store is off: no %s." % self.env_path, out)


if __name__ == "__main__":
    unittest.main()
