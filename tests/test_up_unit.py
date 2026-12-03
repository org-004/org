"""The pump's and the dashboard's units, as incus/up.sh writes them: unquoted here-documents that bash expands.

A backquoted `org down` once sat in a comment inside it, so every `org up` and `org upgrade` with
`org` on PATH ran `org down` halfway through writing the unit: the dashboard was stopped, the turn
that ran the upgrade died with it, and the unit file was left empty (masked), so the loop went quiet.
"""
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

UP = Path(__file__).resolve().parent.parent / "incus" / "up.sh"


def unit_block() -> str:
    """Both units' here-documents: the pump's, then the dashboard's."""
    text = UP.read_text()
    m = re.search(r'^pump_unit="\$HOME/\.config/systemd/user/org-pump\.service"\n.*?^UNIT\n.*?'
                  r'^unit="\$HOME/\.config/systemd/user/org-dash\.service"\n.*?^UNIT\n', text, re.S | re.M)
    assert m, "the units' here-documents were not found in up.sh"
    return m.group(0)


class UnitHereDocument(unittest.TestCase):
    def test_runs_no_command(self):
        with tempfile.TemporaryDirectory() as home:
            bin_ = Path(home) / "bin"
            bin_.mkdir()
            ran = Path(home) / "ran"
            trap = bin_ / "org"
            trap.write_text("#!/bin/sh\necho \"$@\" >> %s\n" % ran)
            trap.chmod(0o755)
            env = dict(os.environ, HOME=home, PATH="%s:%s" % (bin_, os.environ.get("PATH", "/usr/bin:/bin")))
            p = subprocess.run(["bash", "-euc", unit_block()], env=env, capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertFalse(ran.exists(), "the unit's text ran org: %s" % (ran.read_text() if ran.exists() else ""))
            unit = (Path(home) / ".config/systemd/user/org-dash.service").read_text()
            self.assertIn("ExecStart=%s/.local/bin/org dash --no-open" % home, unit)
            self.assertIn("KillMode=process", unit)
            self.assertNotIn("`", unit)
            pump = (Path(home) / ".config/systemd/user/org-pump.service").read_text()
            self.assertIn("ExecStart=%s/.local/bin/org pump --serve" % home, pump)
            self.assertIn("Restart=always", pump)
            self.assertIn("KillMode=process", pump)
            self.assertNotIn("`", pump)

    def test_up_starts_and_down_stops_both(self):
        text = UP.read_text()
        for unit in ("org-pump.service", "org-dash.service"):
            self.assertIn("systemctl --user enable -q %s" % unit, text)
            self.assertIn("systemctl --user restart %s" % unit, text)
            self.assertIn("systemctl --user disable --now %s" % unit, text)


if __name__ == "__main__":
    unittest.main()
