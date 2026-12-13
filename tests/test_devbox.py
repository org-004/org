"""The dev box (org/devbox.py, incus/dev.sh), against the simulated `incus`.

Everything here reaches only tests/fake_incus.py. The dev template is built by the real code
from a copy of incus/ whose dev.sh only keeps what it was told and says what the real one says,
because the real one installs software and writes /etc as root and a "container's" commands
run on this machine. What a box is handed is taken by the real code: it writes under the
container's home, and the stand-in gives each container its own /run/org and /etc/ssh.
"""
import argparse
import json
import shutil
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_box as boxes  # noqa: E402  (the module, not its classes: unittest would run those twice)
import test_incus as base  # noqa: E402
from org import devbox  # noqa: E402
from org.transport import Incus  # noqa: E402

STAGE = """echo "$ORG_DEV_WORKSPACE|$ORG_DEV_REPOS|$ORG_DEV_VSCODE|$ORG_DEV_EXTENSIONS|$ORG_DEV_UNASKED|$ORG_DEV_CLAUDE_MODEL|$ORG_DEV_VSCODE_SETTINGS" > "$HOME/dev-told"
cat "$ORG_SECRETS_DIR/github-token" > "$HOME/token-while-building" 2>/dev/null
mkdir -p "$HOME/$ORG_DEV_WORKSPACE"
%s
echo sshd=yes
echo login=%s
"""
COMMIT = "c1c08d4bc39acf595a956a93846b9cd257d466af"
KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEexampleexampleexampleexampleexampleexample a test"


class DevCase(boxes.BoxCase):
    def setUp(self):
        super().setUp()
        old = devbox.INCUS_DIR
        self.addCleanup(lambda: setattr(devbox, "INCUS_DIR", old))
        devbox.INCUS_DIR = self.incus_dir
        self.stage()
        self.configure(dev={"workspace": "ws", "repos": ["o/one", "o/two"], "claude_model": "opus"})

    def stage(self, login="no"):
        # The same text whether or not it is to fail: a template is named after its stage's text.
        self.fails = self.tmp / "the-stage-fails"
        (self.incus_dir / "dev.sh").write_text(STAGE % ('[ ! -e "%s" ] || echo "failed=clone o/two"' % self.fails, login))

    def cfg(self):
        return self.ledger.config()

    def new(self, name="a", handed=None, **more):
        return devbox.new(name, self.cfg(), handed, log=self.said.append, **more)

    def home(self, container):
        return self.box(container) / "home"

    def config_of(self, container):
        return Incus.info(container)["expanded_config"]


class TheDevTemplate(DevCase):
    def test_it_is_a_copy_of_the_box_template_with_the_stage_run_in_it_once(self):
        name = devbox.template(self.cfg(), COMMIT, log=self.said.append)
        self.assertRegex(name, r"^org-dev-[0-9a-f]{12}$")
        self.assertEqual(self.state(name), "stopped")
        self.assertEqual(self.config_of(name)[devbox.BUILT], name)
        self.assertFalse(self.config_of(name).get(boxes.box.BUILT), "it is not listed as a box template")
        home = self.home(name)
        self.assertEqual((home / "was-given").read_text(), "clang-tidy-18\n", "the box template's tools came with the copy")
        self.assertEqual((home / "dev-told").read_text(),
                         "ws|o/one o/two|%s|anthropic.claude-code openai.chatgpt|1|opus|{}\n" % COMMIT)
        # The clones need the GitHub token: it was in the container's memory while the stage ran,
        # and a container that stopped holds none.
        self.assertEqual((home / "token-while-building").read_text().strip(), base.GITHUB_TOKEN)
        self.assertFalse((home / ".run-org" / "github-token").exists())
        before = len(self.calls())
        self.assertEqual(devbox.template(self.cfg(), COMMIT, log=self.said.append), name)
        self.assertEqual([c[0] for c in self.calls()[before:]], ["list"], "found, not built again")

    def test_it_is_named_after_what_it_is_built_from(self):
        s = devbox.settings(self.cfg())
        name = devbox.template_name(s, COMMIT)
        self.assertNotEqual(devbox.template_name(s, None), name, "another editor build, or none")
        self.assertNotEqual(devbox.template_name(dict(s, repos=["o/one"]), COMMIT), name)
        self.assertNotEqual(devbox.template_name(dict(s, unasked=False), COMMIT), name)
        (self.incus_dir / "dev.sh").write_text("# changed\n")
        self.assertNotEqual(devbox.template_name(s, COMMIT), name)
        self.stage()
        (self.incus_dir / "template.json").write_text('{"packages": ["xvfb"]}')
        self.assertNotEqual(devbox.template_name(s, COMMIT), name, "the box template it is a copy of is another")
        # A setting that the template is not built from does not rename it.
        (self.incus_dir / "template.json").write_text('{"packages": ["clang-tidy-18"]}')
        noted = [{"repo": "o/one", "tier": "PROD", "what": "the product"}, "o/two"]
        self.assertEqual(devbox.template_name(dict(s, memory="2GiB", agents_preamble="@one/AGENTS.md", repos=noted), COMMIT), name)

    def test_without_an_editor_build_no_extensions_are_asked_for(self):
        name = devbox.template(self.cfg(), None, log=self.said.append)
        self.assertEqual((self.home(name) / "dev-told").read_text(), "ws|o/one o/two|||1|opus|{}\n")

    def test_one_whose_stage_did_not_finish_is_never_copied_and_is_built_again(self):
        self.fails.write_text("")
        with self.assertRaises(devbox.DevBoxError) as cm:
            self.new()
        self.assertIn("these did not finish: clone o/two", str(cm.exception))
        name = devbox.template_name(devbox.settings(self.cfg()), None)
        self.assertFalse(self.config_of(name).get(devbox.BUILT))
        self.assertEqual(self.state(name), "stopped", "left for a look, and holding no token")
        self.assertIsNone(Incus.info("dev-a"), "no box was made of it")
        self.fails.unlink()
        self.assertTrue(self.new()["created"])
        self.assertIn("box: %s was not built to its end; building it again" % name, self.said)

    def test_one_with_a_login_in_it_is_refused(self):
        self.stage(login="yes")
        with self.assertRaises(devbox.DevBoxError) as cm:
            self.new()
        self.assertIn("a template must be blank", str(cm.exception))


class ADevBox(DevCase):
    def test_new_makes_it_hands_it_its_logins_and_says_how_to_reach_it(self):
        facts = self.new(handed={"authorized_key": KEY, "codex_auth": '{"sign-in": "codex-secret-1"}'}, vscode=COMMIT)
        self.assertEqual(facts["name"], "a")
        self.assertEqual(facts["container"], "dev-a")
        self.assertTrue(facts["created"])
        self.assertEqual(facts["sshd"], "/usr/local/sbin/org-dev-sshd")
        home = self.home("dev-a")
        self.assertEqual(facts["folder"], str(home / "ws"))
        config = self.config_of("dev-a")
        self.assertEqual(config[devbox.NAMED], "a")
        self.assertEqual(config["limits.memory"], "6GiB")
        self.assertFalse(config.get(devbox.BUILT), "a box is not a template")
        self.assertFalse(config.get(boxes.box.BUILT), "nor a box template, which `org box ls` would list it as")
        self.assertEqual(self.state("dev-a"), "running")
        # The two tokens of this installation, in the box's memory, readable by its user alone.
        for name, token in (("github-token", base.GITHUB_TOKEN), ("claude-token", base.CLAUDE_TOKEN)):
            path = home / ".run-org" / name
            self.assertEqual(path.read_text(), token + "\n")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual((home / ".ssh" / "authorized_keys").read_text(), KEY + "\n")
        self.assertEqual((home / ".codex" / "auth.json").read_text(), '{"sign-in": "codex-secret-1"}')
        self.assertIn("name = Ada Example", (home / ".gitconfig").read_text())
        if shutil.which("ssh-keygen"):
            self.assertEqual(facts["host_key"], " ".join((home / "etc-ssh" / "ssh_host_ed25519_key.pub").read_text().split()[:2]))
        # Nothing it was handed was an argument of a command.
        said = json.dumps(self.calls())
        for secret in (base.GITHUB_TOKEN, base.CLAUDE_TOKEN, KEY, "codex-secret-1"):
            self.assertNotIn(secret, said)

    def test_a_second_new_finds_it_and_replaces_only_what_is_handed_anew(self):
        first = self.new(handed={"authorized_key": KEY, "codex_auth": "first"})
        home = self.home("dev-a")
        (home / "ws" / "work-in-progress").write_text("the box's own\n")
        (home / ".run-org" / "github-token").unlink()  # as after a restart: memory holds nothing
        again = self.new(handed={"authorized_key": KEY + " again", "codex_auth": "second",
                                 "github_token": "github_pat_handed", "git_name": "Bo", "git_email": "bo@example.test"})
        self.assertFalse(again["created"])
        self.assertEqual(again["host_key"], first["host_key"], "the same box answers with the same key")
        self.assertEqual((home / "ws" / "work-in-progress").read_text(), "the box's own\n")
        self.assertEqual((home / ".run-org" / "github-token").read_text(), "github_pat_handed\n", "the hand-over's own token")
        self.assertEqual((home / ".ssh" / "authorized_keys").read_text(), KEY + " again\n")
        # Codex rewrites its sign-in: it is not replaced.
        self.assertEqual((home / ".codex" / "auth.json").read_text(), "first")
        self.assertIn("name = Bo", (home / ".gitconfig").read_text())
        self.assertEqual(len([c for c in self.calls() if c[0] == "copy" and "dev-a" in c]), 1)

    def test_a_stopped_one_is_started_and_handed_its_tokens_again(self):
        self.new()
        self.incus("stop", "dev-a")
        self.assertFalse((self.home("dev-a") / ".run-org" / "github-token").exists(), "memory went with the stop")
        self.assertFalse(self.new()["created"])
        self.assertEqual(self.state("dev-a"), "running")
        self.assertEqual((self.home("dev-a") / ".run-org" / "github-token").read_text(), base.GITHUB_TOKEN + "\n")

    def test_the_agents_instructions_are_in_the_template_and_are_the_role_file_filled_in(self):
        (self.incus_dir / "dev-agents.md").write_text("# {{workspace}} workspace\n\n{{repositories}}\n\nThe rules.\n")
        self.configure(dev={"workspace": "ws", "memory": "none", "agents_preamble": "@two/AGENTS.md",
                            "repos": [{"repo": "o/one", "tier": "PROD", "what": "the product | its docs"}, "o/two"]})
        template = devbox.template(self.cfg(), None, log=self.said.append)
        text = ("@two/AGENTS.md\n\n# ws workspace\n\n| Folder | Tier | What it is |\n|---|---|---|\n"
                "| `one` | PROD | the product \\| its docs |\n| `two` |  |  |\n\nThe rules.\n")
        self.assertEqual((self.home(template) / "ws" / "AGENTS.md").read_text(), text)
        self.assertEqual((self.home(template) / "dev-told").read_text().split("|")[1], "o/one o/two", "the stage clones by name alone")
        # The role file changes after the template was built: a box made now has it as it is now.
        (self.incus_dir / "dev-agents.md").write_text("# newer\n")
        self.new()
        mine = self.home("dev-a") / "ws" / "AGENTS.md"
        self.assertEqual(mine.read_text(), "@two/AGENTS.md\n\n# newer\n")
        self.assertNotIn("limits.memory", self.config_of("dev-a"))
        # In a box that exists the instructions are the box's: a second `new` leaves them.
        mine.write_text("# edited in the box\n")
        self.assertFalse(self.new()["created"])
        self.assertEqual(mine.read_text(), "# edited in the box\n")
        # Another file of this machine in place of org's own, and a list with no repository in it.
        other = self.tmp / "other.md"
        other.write_text("{{repositories}}\n")
        self.configure(dev={"workspace": "ws", "agents_md": str(other)})
        self.assertEqual(devbox.instructions(devbox.settings(self.cfg())), "None is cloned here yet.\n")
        self.configure(dev={"agents_md": str(self.tmp / "missing.md")})
        with self.assertRaises(devbox.DevBoxError):
            devbox.instructions(devbox.settings(self.cfg()))

    def test_the_role_file_this_repository_keeps_names_no_installation(self):
        text = (base.ROOT / "incus" / "dev-agents.md").read_text()
        for mark in ("{{workspace}}", "{{repositories}}"):
            self.assertEqual(text.count(mark), 1, mark)
        self.assertNotIn("org-004", text)
        filled = devbox.instructions(dict(devbox.DEFAULTS, repos=["o/one"], workspace="ws"))
        self.assertNotIn("{{", filled)
        self.assertIn("| `one` |", filled)

    def test_what_is_not_a_name_a_size_or_a_hand_over_is_refused_before_anything_is_made(self):
        for name in ("A", "-a", "a_b", "", "a" * 41):
            with self.assertRaises(devbox.DevBoxError):
                self.new(name)
        with self.assertRaises(devbox.DevBoxError):
            self.new(memory="lots")
        with self.assertRaises(devbox.DevBoxError):
            self.new(vscode="main")
        for text in ("[1]", '{"github_token": 3}', '{"githubtoken": "x"}', '{"agents_md": "# not handed over"}', "not json"):
            with self.assertRaises(devbox.DevBoxError):
                devbox.hand_over(text)
        self.assertEqual(devbox.hand_over(""), {})
        self.assertEqual(devbox.hand_over('{"authorized_key": "k"}'), {"authorized_key": "k"})
        self.assertEqual([c for c in self.calls() if c[0] in ("copy", "init")], [])

    def test_a_name_under_the_engineers_prefix_is_refused(self):
        self.configure(prefix="dev-", dev={"workspace": "ws"})
        with self.assertRaises(Exception) as cm:
            self.new()
        self.assertIn("engineers' prefix", str(cm.exception))

    def test_settings_of_the_wrong_shape_are_refused_by_name(self):
        for dev, word in (({"repos": ["one"]}, "repos"), ({"repos": "o/one"}, "repos"), ({"extensions": ["x; rm -rf /"]}, "extensions"),
                          ({"workspace": "a/b"}, "workspace"), ({"claude_model": "opus; true"}, "claude_model"),
                          ({"unasked": "yes"}, "unasked"), ({"memory": "6"}, "memory"), ({"vscode_settings": []}, "vscode_settings"),
                          ({"repos": [{"repo": "o/one", "why": "x"}]}, "repos"), ({"repos": [{"repo": "o/one", "what": "a\nb"}]}, "repos"),
                          ({"repos": [{"tier": "PROD"}]}, "repos"), ({"agents_md": 3}, "agents_md"),
                          ({"agents_preamble": ["@x"]}, "agents_preamble"), ({"repo": ["o/one"]}, "`repo`")):
            self.configure(dev=dev)
            with self.assertRaises(devbox.DevBoxError) as cm:
                devbox.settings(self.cfg())
            self.assertIn(word, str(cm.exception))
        self.configure()
        self.assertEqual(devbox.settings(self.cfg()), devbox.DEFAULTS)

    def test_ls_names_it_and_rm_deletes_only_a_dev_box(self):
        self.new()
        template = devbox.template_name(devbox.settings(self.cfg()), None)
        rows = devbox.listing()
        self.assertEqual([(r[0], r[1]) for r in rows], [("dev-a", "Running"), (template, "template")])
        self.assertEqual(rows[0][2], "dev box a")
        # The build boxes' listing knows neither: only its own template, which is the current one.
        self.assertEqual([(r[0], r[2]) for r in boxes.box.listing()], [(boxes.box.template_name(), "current")])
        self.assertTrue(devbox.remove("a", self.cfg(), log=self.said.append))
        self.assertIsNone(Incus.info("dev-a"))
        self.assertFalse(devbox.remove("a", self.cfg(), log=self.said.append), "there is none now")
        self.container("dev-b")  # something else under the name: not of org's making
        with self.assertRaises(devbox.DevBoxError):
            devbox.remove("b", self.cfg(), log=self.said.append)
        self.assertIsNotNone(Incus.info("dev-b"))

    def test_the_command_reads_the_hand_over_from_its_input_and_prints_how_to_reach_the_box(self):
        from io import StringIO
        from unittest import mock

        args = argparse.Namespace(action="new", name="a", memory=None, vscode=None, hand_over="-", json=True)
        out = StringIO()
        with mock.patch.object(sys, "stdin", StringIO(json.dumps({"authorized_key": KEY}))), mock.patch.object(sys, "stdout", out):
            self.assertEqual(devbox.main(args, self.cfg()), 0)
        facts = json.loads(out.getvalue())
        self.assertEqual((facts["name"], facts["container"], facts["user"]), ("a", "dev-a", "root"))
        self.assertEqual((self.home("dev-a") / ".ssh" / "authorized_keys").read_text(), KEY + "\n")
        gone = argparse.Namespace(action="rm", name="a")
        self.assertEqual(devbox.main(gone, self.cfg()), 0)
        self.assertEqual(devbox.main(gone, self.cfg()), 1, "nothing left to delete is said as an error")


if __name__ == "__main__":
    unittest.main()
