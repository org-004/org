"""The public page (dashboard/app.js) on an invented fixture (tests/dash_fixture.py), run in node with
a stand-in for the browser's document (tests/dash_page.js): one tab per venture beside Overview, a
venture's programs inside it, paused ventures and programs marked, and a store from before
ventures shown as before."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))

import dash_fixture  # noqa: E402

DASH = ROOT / "dashboard"
NODE = shutil.which("node", path=os.environ.get("ORG_TEST_NODE_PATH", "") + os.pathsep + "/usr/bin:/usr/local/bin")


def pages(data, *hashes):
    """What a visitor sees at each address, the page having been opened at the first."""
    with tempfile.TemporaryDirectory(prefix="org-dash-page-") as tmp:
        path = Path(tmp) / "fixture.json"
        path.write_text(json.dumps(data))
        p = subprocess.run([NODE, str(ROOT / "tests" / "dash_page.js"), str(DASH / "app.js"), str(path), *hashes],
                           capture_output=True, text=True, timeout=120)
    if p.returncode != 0:
        raise AssertionError(p.stderr[-2000:])
    got = json.loads(p.stdout)
    if "crash" in got:
        raise AssertionError(got["crash"])
    if got["errors"]:
        raise AssertionError(got["errors"])
    return got["pages"]


labels = lambda tabs: [t["label"] for t in tabs]  # noqa: E731
current = lambda tabs: [t["label"] for t in tabs if t["current"]]  # noqa: E731
paused = lambda tabs: [t["label"] for t in tabs if t["paused"]]  # noqa: E731


@unittest.skipUnless(NODE, "node not installed")
class Ventures(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = dash_fixture.make()
        cls.seen = pages(cls.data, "", "solar-bay-cell/bay-cell", "rover-cell", "solar-bay-assembly", "solar-bay-cell", "solar-bay-cell/cell-layout", "solar-bay-cell/platform-health")

    def test_the_top_tabs_are_overview_and_one_a_venture_the_active_first_and_the_paused_marked(self):
        tabs = self.seen[""]["tabs"]
        self.assertEqual(labels(tabs), ["Overview", "solar-bay-cell", "solar-bay-assembly"])
        self.assertEqual([t["href"] for t in tabs], ["#overview", "#solar-bay-cell", "#solar-bay-assembly"])
        self.assertEqual(paused(tabs), ["solar-bay-assembly"])
        self.assertEqual(current(tabs), ["Overview"])
        self.assertIsNone(self.seen[""]["subtabs"])

    def test_overview_groups_spend_and_measures_by_venture(self):
        o = self.seen[""]
        self.assertEqual([re.split(r"\s{2}", g)[0] for g in o["groups"]], ["solar-bay-cell", "solar-bay-assemblypaused", "Other programs"])
        # bay-cell 6.40 + 3.10 + 2.20 and its turns 1.20 + 0.70, platform-health 4.05 + 7.80 and 0.90: of $1,800 (90% of $2,000).
        self.assertIn("$26.35 spent of $1,800.00 to share", o["groups"][0])
        self.assertIn("$0.00 spent", o["groups"][1])
        self.assertEqual(o["h3"], ["solar-bay-cell", "solar-bay-assemblypaused"])
        self.assertEqual(o["cards"][:3], ["#solar-bay-cell/bay-cell", "#solar-bay-cell/platform-health", "#solar-bay-cell/cell-layout"])
        self.assertIn("#solar-bay-assembly/rover-cell", o["cards"])
        self.assertEqual(o["warnings"], [])

    def test_the_footer_links_each_venture_s_repositories_as_the_rows_name_them(self):
        o = self.seen[""]
        self.assertEqual(o["footerText"], "The work itself: solar-bay-cell: example-org/solar-bay-cell, example-org/org; "
                                          "solar-bay-assembly: example-org/solar-bay-assembly, example-org/org.")
        self.assertIn("https://github.com/example-org/solar-bay-assembly", o["footer"])
        for name in ("app.js", "index.html"):
            self.assertNotIn("github.com/org-004", (DASH / name).read_text(), "no repository is written into the page")

    def test_a_program_of_a_venture_opens_at_its_shared_address(self):
        p = self.seen["solar-bay-cell/bay-cell"]
        self.assertEqual(current(p["tabs"]), ["solar-bay-cell"])
        self.assertEqual(labels(p["subtabs"]), ["All its programs", "bay-cell", "platform-health", "cell-layout"])
        self.assertEqual(current(p["subtabs"]), ["bay-cell"])
        self.assertEqual(paused(p["subtabs"]), ["cell-layout"])
        self.assertEqual(p["h2"][1], "solar-bay-cell active")
        self.assertRegex(p["h2"][2], r"^6 bay-cell, \w+ \d+ – \w+ \d+$")
        self.assertEqual(p["h2"][3:], ["KPIs", "Task graph", "Runs (3)", "Manager turns (2)"])
        self.assertEqual(p["h3"], ["Seconds a bay takes to leave the square"])
        self.assertEqual(p["notes"], ["Active: 2 of its 3 programs have a share of the budget."])

    def test_platform_health_shows_the_figures_computed_from_the_ledger_as_cards_by_the_day(self):
        p = self.seen["solar-bay-cell/platform-health"]
        self.assertEqual(p["h3"], ["Seconds of the landing check", "Runs that did not end done", "Processes killed for memory",
                                   "Dollars spent over forecast", "Slot-hours idle while budget remained"])
        for series in ("Failed or partial", "Stopped", "Container (cgroup OOM)", "Node watcher (memwatch)", "Median", "Worst"):
            self.assertIn(series, p["text"])
        self.assertIn("11.3 h", p["text"])  # the newest day's idle slot-hours

    def test_an_address_from_before_ventures_opens_the_program_in_its_venture(self):
        p = self.seen["rover-cell"]
        self.assertEqual(current(p["tabs"]), ["solar-bay-assembly"])
        self.assertEqual(current(p["subtabs"]), ["rover-cell"])
        self.assertTrue(p["h2"][2].startswith("1 rover-cell, "), p["h2"])
        self.assertEqual(p["h3"], ["Placement error"])

    def test_a_paused_venture_says_so_at_the_top_of_its_page(self):
        p = self.seen["solar-bay-assembly"]
        self.assertEqual(p["h2"][1], "solar-bay-assembly paused")
        self.assertTrue(p["notes"][0].startswith("Paused: every program of this venture has a share of 0%"))
        self.assertEqual(paused(p["subtabs"]), ["rover-cell", "field-placement", "platform", "site"])
        self.assertEqual(p["cards"], ["#solar-bay-assembly/rover-cell", "#solar-bay-assembly/field-placement", "#solar-bay-assembly/platform", "#solar-bay-assembly/site"])
        self.assertEqual(current(p["subtabs"]), ["All its programs"])

    def test_a_paused_program_of_an_active_venture_is_marked(self):
        self.assertEqual(self.seen["solar-bay-cell"]["h2"][1], "solar-bay-cell active")
        p = self.seen["solar-bay-cell/cell-layout"]
        self.assertTrue(p["h2"][2].endswith("paused"), p["h2"])
        self.assertTrue(p["notes"][-1].startswith("Paused: this program's share of the budget is 0%"))

    def test_a_program_with_no_venture_goes_under_other_programs(self):
        data = json.loads(json.dumps(self.data))
        for row in data["org_programs"]:
            if row["program"] == "site":
                row["venture"] = None
        p = pages(data, "", "site")
        # Its one program is at 0%, so it is paused too, and comes after the active venture.
        self.assertEqual(labels(p[""]["tabs"]), ["Overview", "solar-bay-cell", "solar-bay-assembly", "Other programs"])
        self.assertEqual(paused(p[""]["tabs"]), ["solar-bay-assembly", "Other programs"])
        self.assertEqual(current(p["site"]["tabs"]), ["Other programs"])
        self.assertEqual(current(p["site"]["subtabs"]), ["site"])


@unittest.skipUnless(NODE, "node not installed")
class BeforeVentures(unittest.TestCase):
    """The store until the installation is upgraded: rows with no venture. The page is as it was."""

    def test_the_tabs_are_the_programs_and_every_address_opens_its_program_with_no_error(self):
        data = dash_fixture.without_ventures(dash_fixture.make())
        seen = pages(data, "", "rover-cell", "solar-bay-cell/bay-cell", "solar-bay-cell")
        o = seen[""]
        self.assertEqual(labels(o["tabs"]), ["Overview", "rover-cell", "field-placement", "platform", "site", "bay-cell", "platform-health", "cell-layout"])
        self.assertEqual((o["subtabs"], o["groups"], o["warnings"], o["footer"]), (None, [], [], []))
        self.assertIn("#bay-cell", o["cards"])
        self.assertEqual(current(seen["rover-cell"]["tabs"]), ["rover-cell"])
        self.assertTrue(seen["rover-cell"]["h2"][1].startswith("1 rover-cell, "))
        self.assertEqual(current(seen["solar-bay-cell/bay-cell"]["tabs"]), ["bay-cell"])
        self.assertEqual(current(seen["solar-bay-cell"]["tabs"]), ["Overview"])
        for p in seen.values():
            self.assertEqual(p["warnings"], [])


class Published(unittest.TestCase):
    def test_the_page_keeps_its_policy_and_runs_no_inline_script(self):
        html = (DASH / "index.html").read_text()
        self.assertIn("default-src 'none'; script-src 'self' https://cdn.jsdelivr.net;", html)
        self.assertEqual(re.findall(r"<script>", html), [])
        self.assertIn('<span id="repos">', html)

    def test_the_view_gives_venture_and_repos_last(self):
        sql = (DASH / "read-policy.sql").read_text()
        self.assertIn("public.dash_text(measure) as measure, updated_at, venture, repos\n  from public.org_programs;", sql)
        self.assertIn("alter table public.org_programs add column if not exists venture text;", sql)


if __name__ == "__main__":
    unittest.main()
