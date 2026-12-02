"""The dashboard's unit, as incus/up.sh writes it: an unquoted here-document that bash expands.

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
    text = UP.read_text()
    m = re.search(r'^unit="\$HOME/\.config/systemd/user/org-dash\.service"\n.*?^UNIT\n', text, re.S | re.M)
    assert m, "the unit's here-document was not found in up.sh"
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


if __name__ == "__main__":
    unittest.main()
