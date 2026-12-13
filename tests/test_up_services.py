"""`org up` and its two services: the pump and the dashboard, each on unless its setting says false.

The real incus/up.sh, as tests/test_cache.py runs it, with a `systemctl` that answers and keeps
what it was asked. A machine that only holds boxes for someone to work in sets both to false.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_cache as caches  # noqa: E402  (the module, not its classes: unittest would run those twice)
from org.util import read_json, write_json  # noqa: E402

SYSTEMCTL = '#!/bin/sh\necho "$*" >> "%s"\n'


class TheServices(caches.CacheCase):
    def up_with(self, **settings):
        self.configure(cache={"enabled": False})
        cfg = read_json(self.ledger.config_path, {})
        cfg.update(settings)
        write_json(self.ledger.config_path, cfg)
        self.up(args=("--help",))  # makes the copy of the checkout and its tools, and does nothing else
        self.asked = self.tmp / "systemctl.log"
        (self.tmp / "tools" / "systemctl").write_text(SYSTEMCTL % self.asked)
        p = self.up()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout, self.asked.read_text().splitlines()

    def test_both_run_unless_a_setting_says_otherwise(self):
        said, asked = self.up_with()
        self.assertEqual(asked, ["--user daemon-reload", "--user enable -q org-pump.service", "--user restart org-pump.service",
                                 "--user enable -q org-dash.service", "--user restart org-dash.service"])
        self.assertIn("pump: org-pump.service is running", said)
        self.assertIn("dashboard: http://", said)

    def test_one_switched_off_is_stopped_and_left_stopped(self):
        said, asked = self.up_with(pump={"enabled": False}, dash={"enabled": False})
        self.assertEqual(asked, ["--user daemon-reload", "--user disable --now org-pump.service", "--user disable --now org-dash.service"])
        self.assertIn("pump: switched off (pump.enabled is false)", said)
        self.assertIn("dashboard: switched off (dash.enabled is false)", said)

    def test_each_has_its_own_switch(self):
        _, asked = self.up_with(pump={"enabled": False})
        self.assertEqual(asked, ["--user daemon-reload", "--user disable --now org-pump.service",
                                 "--user enable -q org-dash.service", "--user restart org-dash.service"])


if __name__ == "__main__":
    unittest.main()
