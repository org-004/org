"""Root on the nodes for the engineers of a program the owner listed (`manager.root_programs`): what dispatch
hands the container (dispatch.push_node_root), and to whom it hands nothing."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from org import dispatch  # noqa: E402
from org.ledger import Ledger  # noqa: E402
from org.util import write_json  # noqa: E402

KEY = "-----BEGIN OPENSSH PRIVATE KEY-----\nnot a real key\n-----END OPENSSH PRIVATE KEY-----\n"


class Recorder:
    def __init__(self):
        self.calls = []

    def run(self, cmd, input=None, timeout=None, check=True):
        self.calls.append((cmd, input))
        return subprocess.CompletedProcess(cmd, 0, b"", b"")


class NodeRoot(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="org-node-root-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), ignore_errors=True)
        self.ledger = Ledger(self.tmp / "ledger")
        self.ledger.init()
        self.secrets = self.tmp / "secrets"
        self.secrets.mkdir()
        (self.secrets / "node-root-key").write_text(KEY)
        patcher = mock.patch.dict(os.environ, {"ORG_SECRETS_DIR": str(self.secrets)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.manager(root=True, root_programs=["platform"], root_nodes={"vm": "10.128.0.3", "w1": "10.128.0.4", "bad name": "1.2.3.4",
                                                                       "w2": "10.0.0.1; rm -rf /"})
        self.said = []

    def manager(self, **kw):
        write_json(self.ledger.config_path, dict(self.ledger.config(), manager=dict({"direct": True}, **kw)))

    def push(self, program="platform", kind="incus"):
        tr = Recorder()
        done = dispatch.push_node_root(self.ledger, tr, {"kind": kind, "name": "org-eng-1-x-r1"}, program, self.said.append)
        return done, tr.calls

    def test_a_listed_programs_engineer_gets_the_key_over_stdin_and_the_nodes_by_name(self):
        done, calls = self.push()
        self.assertTrue(done)
        (put, key), (script, none) = calls
        self.assertIn('cat > "$d/node-root-key"', put)
        self.assertEqual(key.decode(), KEY)
        self.assertNotIn("BEGIN OPENSSH", script, "the key is never on a command line")
        self.assertIsNone(none)
        self.assertIn('echo "Host vm"', script)
        self.assertIn('echo "  HostName 10.128.0.4"', script)
        self.assertIn('echo "Host node vm w1"', script)
        self.assertNotIn("rm -rf", script, "a value that is not a plain name or address is left out")
        self.assertNotIn("bad name", script)
        self.assertEqual(self.said, ["root on the nodes: key copied in; ssh node, ssh vm, ssh w1"])

    def test_nobody_else_gets_anything(self):
        for program, kind in (("rover-cell", "incus"), (None, "incus"), ("platform", "docker"), ("platform", "ssh")):
            self.assertEqual(self.push(program, kind), (False, []), (program, kind))
        self.manager(root_programs=["platform"])  # without manager.root
        self.assertEqual(self.push(), (False, []))
        self.manager(root=True, root_programs=["platform"], direct=False)
        self.assertEqual(self.push(), (False, []))

    def test_without_the_key_on_this_side_it_says_so_and_hands_nothing(self):
        (self.secrets / "node-root-key").unlink()
        self.assertEqual(self.push(), (False, []))
        self.assertIn("no node-root-key", self.said[0])


if __name__ == "__main__":
    unittest.main()
