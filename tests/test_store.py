"""The durable store (org/store.py): the ledger's rows copied to a Postgres database with `psql`.

No database is reached here. `psql` is a script of this file's own that writes down what it was
given: its arguments, the PG* variables of its environment, and the script on its standard input.
"""
import gzip
import io
import json
import os
import re
import socket
import stat
import sys
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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
        store._state.update(at=0.0, schema=False, error=None, upload_error=None)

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
        sql = store.upsert_sql("org_heartbeat", {"machine": "m1", "at": 10, "release": "abc", "ledger": "/l", "loop": "on", "programs": ["a", "b"]})
        self.assertEqual(sql, "insert into public.org_heartbeat (machine, at, release, ledger, loop, programs, updated_at) values "
                              "('m1', to_timestamp(10.0), 'abc', '/l', 'on', '[\"a\", \"b\"]'::jsonb, now()) on conflict (machine) do update set "
                              "at = excluded.at, release = excluded.release, ledger = excluded.ledger, loop = excluded.loop, "
                              "programs = excluded.programs, updated_at = now();")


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

    def beat_programs(self, sql):
        """The `programs` the heartbeat statement of one script carries, as a list."""
        found = re.search(r"insert into public\.org_heartbeat .*?'(\[[^']*\])'::jsonb, now\(\)", sql)
        return json.loads(found.group(1))

    def test_the_heartbeat_carries_the_keys_org_program_lists(self):
        self.world()
        store.sync(self.ledger, self.t)
        self.assertEqual(self.beat_programs(self.calls()[0]["sql"]), ["rover-cell", "layout-gen", "field-placement", "platform"])
        self.assertEqual(json.loads(store.book_path(self.ledger).read_text())["programs"], ["rover-cell", "layout-gen", "field-placement", "platform"])

    def test_a_program_removed_from_the_ledger_is_absent_from_the_next_pass_s_list_and_no_row_is_deleted(self):
        from org import programs

        self.world()
        store.sync(self.ledger, self.t)
        write_text(programs.path(self.ledger), "\n".join(l for l in programs.path(self.ledger).read_text().splitlines() if "layout-gen" not in l) + "\n")
        # Nothing else changed and the ten minutes are not up: the removal alone sends the heartbeat.
        got = store.sync(self.ledger, self.t + 60)
        self.assertTrue(got["heartbeat"])
        sql = self.calls()[1]["sql"]
        self.assertEqual(self.beat_programs(sql), ["rover-cell", "field-placement", "platform"])
        self.assertNotIn("delete", sql.lower())
        self.assertNotIn("truncate", sql.lower())
        # The list is unchanged now: quiet again until the ten minutes are up.
        self.assertEqual(store.sync(self.ledger, self.t + 120), {"sent": {}, "heartbeat": False})
        self.assertEqual(len(self.calls()), 2)

    def program_rows(self):
        return {r["program"]: r for r in store.rows(self.ledger, self.t)["org_programs"]}

    def test_each_program_s_row_carries_its_venture_and_the_repositories_its_tasks_name(self):
        from org import programs

        self.world()
        write_text(programs.path(self.ledger), programs.path(self.ledger).read_text()
                   .replace("| Share of slot-hours |", "| Share of slot-hours | Venture |").replace("|---|---|---|\n| 1", "|---|---|---|---|\n| 1")
                   .replace("| 45% | 45% |", "| 45% | 45% | solar-bay-assembly |").replace("| 15% | 15% |", "| 15% | 15% | Solar-Bay-Cell |"))
        got = self.program_rows()
        self.assertEqual({k: r["venture"] for k, r in got.items()},
                         {"rover-cell": "solar-bay-assembly", "layout-gen": None, "field-placement": None, "platform": "solar-bay-cell"})
        self.assertEqual((got["platform"]["repos"], got["layout-gen"]["repos"]), (["acme/api", "acme/web"], None))
        store.sync(self.ledger, self.t)
        sql = self.calls()[0]["sql"]
        self.assertIn("alter table public.org_programs add column if not exists venture text;", sql)
        self.assertIn("alter table public.org_programs add column if not exists repos jsonb;", sql)
        self.assertIn("'4 platform', 0.15, 0.15,", sql)
        self.assertIn("'minutes to verified checks, now 20', 'solar-bay-cell', '[\"acme/api\", \"acme/web\"]'::jsonb, now()", sql)


    def test_the_desk_s_own_repository_is_not_listed_for_the_public_page(self):
        # The desk is private: a task may name it, but the page's footer would link a page strangers cannot open.
        self.world()
        write_text(self.ledger.desk / ".git" / "config", '[remote "origin"]\n\turl = https://x-access-token:t@github.com/Acme/API.git\n')
        self.assertEqual(self.program_rows()["platform"]["repos"], ["acme/web"])

    def test_a_table_without_ventures_sends_rows_with_none_as_before(self):
        self.world()
        got = self.program_rows()
        self.assertEqual(sorted(got), ["field-placement", "layout-gen", "platform", "rover-cell"])
        self.assertEqual({r["venture"] for r in got.values()}, {None})
        store.sync(self.ledger, self.t)
        self.assertIn("'4 platform'", self.calls()[0]["sql"])

    def test_a_database_made_by_an_earlier_schema_gets_the_new_columns(self):
        self.world()
        write_json(store.book_path(self.ledger), {"schema": 4})
        store.sync(self.ledger, self.t)
        self.assertIn("add column if not exists venture text", self.calls()[0]["sql"])
        self.assertEqual(read_json(store.book_path(self.ledger))["schema"], store.SCHEMA_VERSION)

    def test_the_schema_adds_the_programs_column_to_a_heartbeat_table_made_before_it(self):
        self.assertIn("alter table public.org_heartbeat add column if not exists programs jsonb;", store.schema_sql())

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


KEY = "sb_secret_Zq9-tEsT-kEy_0123456789"


class Bucket(BaseHTTPRequestHandler):
    """A stand-in for the storage API: buckets and objects in memory, every request written down.
    `server.answer(method, path)` may return (status, body) to answer instead; `server.delay` slows every answer
    (up to `server.gate`: setting it, as every test's cleanup does, lets the held answers go)."""

    def _serve(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else b""
        srv = self.server
        srv.requests.append({"method": self.command, "path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body})
        srv.gate.wait(srv.delay)
        got = srv.answer(self.command, self.path)
        if got is None:
            if self.command == "GET" and self.path.startswith("/storage/v1/bucket/"):
                name = self.path.rsplit("/", 1)[1]
                got = (200, {"id": name, "name": name, "public": srv.buckets[name]}) if name in srv.buckets else (400, {"statusCode": "404", "error": "Bucket not found", "message": "Bucket not found"})
            elif self.command == "POST" and self.path == "/storage/v1/bucket":
                made = json.loads(body)
                srv.buckets[made["id"]] = made["public"]
                got = (200, {"name": made["id"]})
            elif self.command == "POST" and self.path.startswith("/storage/v1/object/"):
                srv.objects[self.path[len("/storage/v1/object/"):]] = body
                got = (200, {"Key": self.path, "Id": "x"})
            else:
                got = (404, {"message": "no such route"})
        data = json.dumps(got[1]).encode()
        try:
            self.send_response(got[0])
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except OSError:  # the client gave up waiting
            pass

    do_GET = do_POST = _serve

    def log_message(self, *args):
        pass


class Transcripts(StoreCase):
    def setUp(self):
        super().setUp()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), Bucket)
        self.srv.daemon_threads = True
        self.srv.requests, self.srv.buckets, self.srv.objects, self.srv.delay = [], {}, {}, 0.0
        self.srv.answer = lambda method, path: None
        self.srv.gate = threading.Event()
        self.addCleanup(self.srv.gate.set)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        old = os.environ.get("no_proxy")
        self.addCleanup(lambda: os.environ.pop("no_proxy", None) if old is None else os.environ.__setitem__("no_proxy", old))
        os.environ["no_proxy"] = "127.0.0.1,localhost"
        self.base = "http://127.0.0.1:%d" % self.srv.server_address[1]
        self.env_path.write_text("SUPABASE_DB_URL='%s'\nSUPABASE_URL=%s\nSUPABASE_SECRET_KEY=\"%s\"\n" % (URL, self.base, KEY))
        self.host = socket.gethostname()

    def ended(self, state="done", log=True):
        run = self.run_of("platform", state, began=self.t - 5 * HOUR, ended=self.t - 3 * HOUR, cost=2.0)
        write_text(self.ledger.mirror_dir(run) / "events.jsonl", "".join('{"type": "assistant", "n": %d}\n' % i for i in range(500)))
        if log:
            write_text(self.ledger.mirror_dir(run) / "runner.log", "the runner's log of %s\n" % run)
        return run

    def objects(self):
        return [r for r in self.srv.requests if r["path"].startswith("/storage/v1/object/")]

    def test_without_the_key_nothing_is_attempted_and_nothing_is_wrong(self):
        self.ended()
        self.env_path.write_text("SUPABASE_DB_URL='%s'\nSUPABASE_URL=%s\n" % (URL, self.base))
        self.assertIsNone(store.storage(self.ledger))
        self.assertIsNone(store.upload_due(self.ledger, self.t))
        said = []
        store.sync_due(self.ledger, said.append, every=0)
        self.assertEqual((self.srv.requests, said), ([], []))
        self.assertFalse(store.status(self.ledger)["transcripts"]["on"])
        (row,) = [r for r in doctor.checks(self.ledger) if r[1] == "store"]
        self.assertEqual(row[0], "ok")
        self.assertIn("transcripts: off", row[2])
        # Plain http to anywhere but this machine would carry the key unencrypted: not attempted.
        self.env_path.write_text("SUPABASE_URL=http://abc.example.test\nSUPABASE_SECRET_KEY=%s\n" % KEY)
        self.assertIsNone(store.storage(self.ledger))

    def test_an_ended_run_s_files_go_gzipped_to_a_private_bucket_made_once(self):
        run = self.ended()
        running = self.run_of("platform", "executing", began=self.t - HOUR, cost=1.0)
        write_text(self.ledger.mirror_dir(running) / "events.jsonl", '{"type": "assistant"}\n')
        self.assertEqual(store.upload_due(self.ledger, self.t), {"uploaded": 2, "waiting": 0})
        made = [r for r in self.srv.requests if "/bucket" in r["path"]]
        self.assertEqual([(r["method"], r["path"]) for r in made], [("GET", "/storage/v1/bucket/org-transcripts"), ("POST", "/storage/v1/bucket")])
        self.assertEqual(json.loads(made[1]["body"]), {"id": "org-transcripts", "name": "org-transcripts", "public": False})
        events = "org-transcripts/%s/%s/events.jsonl.gz" % (self.host, run)
        self.assertEqual(sorted(self.srv.objects), sorted([events, "org-transcripts/%s/%s/runner.log.gz" % (self.host, run)]))
        self.assertEqual(gzip.decompress(self.srv.objects[events]), (self.ledger.mirror_dir(run) / "events.jsonl").read_bytes())
        self.assertLess(len(self.srv.objects[events]), (self.ledger.mirror_dir(run) / "events.jsonl").stat().st_size)
        h = self.objects()[0]["headers"]
        self.assertEqual((h["apikey"], h["authorization"], h["x-upsert"], h["content-type"]), (KEY, "Bearer " + KEY, "true", "application/gzip"))
        self.assertFalse(any(running in name for name in self.srv.objects))  # a run that has not ended waits
        # A second run ends: its files are uploaded, and the bucket is not asked for again.
        other = self.ended(state="failed", log=False)
        n = len(self.srv.requests)
        self.assertEqual(store.upload_due(self.ledger, self.t + 60), {"uploaded": 1, "waiting": 0})
        self.assertEqual([r["path"] for r in self.srv.requests[n:]], ["/storage/v1/object/org-transcripts/%s/%s/events.jsonl.gz" % (self.host, other)])

    def test_a_file_is_uploaded_once_and_again_only_after_it_changed(self):
        run = self.ended()
        store.upload_due(self.ledger, self.t)
        n = len(self.srv.requests)
        self.assertEqual(store.upload_due(self.ledger, self.t + 60), {"uploaded": 0, "waiting": 0})
        self.assertEqual(len(self.srv.requests), n)
        path = self.ledger.mirror_dir(run) / "events.jsonl"
        kept = read_json(store.book_path(self.ledger))["transcripts"][run + "/events.jsonl"]
        self.assertEqual((kept["size"], kept["mtime"], kept["at"]), (path.stat().st_size, path.stat().st_mtime, self.t))
        self.assertEqual(kept["path"], "org-transcripts/%s/%s/events.jsonl.gz" % (self.host, run))
        with open(path, "a") as f:
            f.write('{"type": "result"}\n')
        self.assertEqual(store.status(self.ledger)["transcripts"]["waiting"], 1)
        self.assertEqual(store.upload_due(self.ledger, self.t + 120), {"uploaded": 1, "waiting": 0})
        (again,) = self.srv.requests[n:]
        self.assertTrue(again["path"].endswith("/%s/events.jsonl.gz" % run))
        self.assertTrue(gzip.decompress(again["body"]).endswith(b'{"type": "result"}\n'))
        self.assertEqual(read_json(store.book_path(self.ledger))["transcripts"][run + "/events.jsonl"]["at"], self.t + 120)

    def test_a_pass_uploads_a_bounded_number_of_files_in_a_bounded_time(self):
        for _ in range(3):
            self.ended()
        self.assertEqual(store.upload_due(self.ledger, self.t, uploads=4), {"uploaded": 4, "waiting": 2})
        self.assertEqual(store.upload_due(self.ledger, self.t, uploads=4), {"uploaded": 2, "waiting": 0})
        self.assertEqual(len(self.srv.objects), 6)
        # A server that answers slowly: the pass ends at its bound, and what it did not upload waits.
        self.ended()
        # The server holds its answer until the test lets it go, so a pass that returns at all has ended at its
        # bound and not at the answer, however late the machine runs it (no wall time is asserted).
        self.srv.delay = 600.0
        with self.assertRaises(store.StoreError) as caught:
            store.upload_due(self.ledger, self.t, seconds=0.4)
        self.srv.gate.set()
        self.srv.gate.clear()
        self.assertIn("timed out", str(caught.exception))
        self.assertEqual(store.status(self.ledger)["transcripts"]["waiting"], 1)
        # A request that ends within the bound is let finish; the next is given what is left of it,
        # and once that is spent the pass ends quietly, with the rest waiting for the next one.
        # The first request (1.8 s) must fit in the pass (3 s) with seconds to spare on a loaded machine; the second
        # has 1.2 s left of its 1.8, so that it is cut short and not waited for shows in the counts (no wall time).
        self.srv.delay = 1.8
        self.assertEqual(store.upload_due(self.ledger, self.t, seconds=3.0), {"uploaded": 1, "waiting": 1})
        self.srv.delay = 0.0
        self.assertEqual(store.upload_due(self.ledger, self.t), {"uploaded": 1, "waiting": 0})

    def test_a_refused_request_hides_the_key_is_said_once_and_is_tried_again(self):
        run = self.ended()
        self.srv.answer = lambda method, path: (403, {"statusCode": "403", "error": "Unauthorized",
                                                      "message": "invalid signature for apikey %s" % KEY}) if "/object/" in path else None
        with self.assertRaises(store.StoreError) as caught:
            store.upload_due(self.ledger, self.t)
        self.assertIn("403 invalid signature for apikey ***", str(caught.exception))
        self.assertNotIn(KEY, str(caught.exception))
        said = []
        store.sync_due(self.ledger, said.append, every=0)
        store.sync_due(self.ledger, said.append, every=0)
        self.assertEqual([w for w in said if "transcripts" in w], ["store: transcripts: StoreError: POST object/org-transcripts/%s/%s/events.jsonl.gz: "
                                                                   "403 invalid signature for apikey ***" % (self.host, run)])
        book = read_json(store.book_path(self.ledger))
        self.assertIn("403", book["last_upload_error"])
        self.assertNotIn("transcripts", book)
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            cli.main(["--home", str(self.ledger.root), "store"])
            cli.main(["--home", str(self.ledger.root), "store", "--sync"])
            cli.main(["--home", str(self.ledger.root), "store", "--json"])
        (row,) = [r for r in doctor.checks(self.ledger) if r[1] == "store"]
        self.assertIn("last upload error", row[2])
        self.assertNotEqual(row[0], "ok")
        self.assertIn("The bucket refused: POST object/", out.getvalue())
        for text in [json.dumps(book), out.getvalue(), " ".join(said), " ".join(row)] + [" ".join(c["argv"]) for c in self.calls()]:
            self.assertNotIn(KEY, text)
        # A server that is not there: the same, without the key.
        self.env_path.write_text("SUPABASE_URL=http://127.0.0.1:9\nSUPABASE_SECRET_KEY=%s\n" % KEY)
        with self.assertRaises(store.StoreError) as caught:
            store.upload_due(self.ledger, self.t)
        self.assertNotIn(KEY, str(caught.exception))
        # The bucket answers again: the next pass uploads, and says so.
        self.env_path.write_text("SUPABASE_URL=%s\nSUPABASE_SECRET_KEY=%s\n" % (self.base, KEY))
        self.srv.answer = lambda method, path: None
        store.sync_due(self.ledger, said.append, every=0)
        self.assertEqual(said[-1], "store: transcripts: uploading again")
        self.assertEqual(len(self.srv.objects), 2)
        self.assertIsNone(read_json(store.book_path(self.ledger))["last_upload_error"])

    def test_a_bucket_that_is_public_is_refused(self):
        self.ended()
        self.srv.buckets["org-transcripts"] = True
        with self.assertRaises(store.StoreError) as caught:
            store.upload_due(self.ledger, self.t)
        self.assertIn("not private", str(caught.exception))
        self.assertEqual((self.objects(), self.srv.buckets), ([], {"org-transcripts": True}))

    def test_a_ledger_that_is_not_the_home_s_sends_nothing(self):
        self.ended()
        cfg = self.ledger.config()
        cfg.pop("store")
        write_json(self.ledger.config_path, cfg)
        held = self.tmp / "run-org"
        held.mkdir()
        (held / "supabase.env").write_text(self.env_path.read_text())
        old = os.environ.get("ORG_SECRETS_DIR")
        self.addCleanup(lambda: os.environ.pop("ORG_SECRETS_DIR", None) if old is None else os.environ.__setitem__("ORG_SECRETS_DIR", old))
        os.environ["ORG_SECRETS_DIR"] = str(held)
        self.assertIsNone(store.storage(self.ledger))
        self.assertIsNone(store.upload_due(self.ledger, self.t))
        store.sync_due(self.ledger, every=0)
        self.assertIsNone(pumpd.one_pass(self.ledger))
        self.assertEqual(self.srv.requests, [])

    def test_org_runs_carries_the_object_s_path_and_upload_time(self):
        self.assertIn("alter table public.org_runs add column if not exists transcript_path text;", store.schema_sql())
        self.assertIn("alter table public.org_runs add column if not exists transcript_at timestamptz;", store.schema_sql())
        run = self.ended()
        row = next(r for r in store.rows(self.ledger, self.t)["org_runs"] if r["run_id"] == run)
        self.assertEqual((row["transcript_path"], row["transcript_at"]), (None, None))
        # The pump's pass: rows, then the upload; the next pass sends the run's row with its path.
        self.assertIsNone(pumpd.one_pass(self.ledger))
        self.assertEqual(len(self.srv.objects), 2)
        store._state["at"] = 0.0
        self.assertIsNone(pumpd.one_pass(self.ledger))
        sql = self.calls()[-1]["sql"]
        self.assertIn("'org-transcripts/%s/%s/events.jsonl.gz'" % (self.host, run), sql)
        self.assertNotIn(KEY, sql)

    def test_org_store_and_the_doctor_count_what_is_uploaded_and_what_waits(self):
        self.ended()
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["--home", str(self.ledger.root), "store"]), 0)
        self.assertIn("Transcripts (bucket org-transcripts): 0 uploaded, 1 waiting, last at never.", out.getvalue())
        (row,) = [r for r in doctor.checks(self.ledger) if r[1] == "store"]
        self.assertIn("transcripts: 0 uploaded, 1 waiting", row[2])
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["--home", str(self.ledger.root), "store", "--sync"]), 0)
        self.assertIn("Uploaded: 2 file(s); 0 file(s) wait for the next pass.", out.getvalue())
        self.assertIn("Transcripts (bucket org-transcripts): 1 uploaded, 0 waiting", out.getvalue())
        (row,) = [r for r in doctor.checks(self.ledger) if r[1] == "store"]
        self.assertEqual(row[0], "ok")
        self.assertIn("transcripts: 1 uploaded, 0 waiting", row[2])
        # The bucket alone, without the database: still uploaded and counted.
        self.ended()
        self.env_path.write_text("SUPABASE_URL=%s\nSUPABASE_SECRET_KEY=%s\n" % (self.base, KEY))
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["--home", str(self.ledger.root), "store", "--sync"]), 0)
        self.assertIn("Uploaded: 2 file(s)", out.getvalue())
        self.assertIn("2 uploaded, 0 waiting", out.getvalue())


if __name__ == "__main__":
    unittest.main()
