#!/bin/sh
# dev.sh: what a dev box has beyond a container built by bootstrap.sh. `org box new` runs this
# once, as root, in a copy of the box template that becomes the dev template (org/devbox.py);
# every dev box is then a copy of that, so a new one needs nothing installed or downloaded.
#
# It leaves, for someone who works in the box through an editor on another machine:
#
#   sshd, installed and never listening   one is started for each connection, on that
#                                         connection's own input and output (/usr/local/sbin/org-dev-sshd)
#   the logins' place in every shell      a login shell and a terminal find the tokens the box is
#                                         handed in memory, and Claude Code on the path
#   the agents' settings                  Claude Code and Codex ask nothing (ORG_DEV_UNASKED=1)
#   clones of the repositories            under ~/$ORG_DEV_WORKSPACE, whole, with their history
#                                         (the agents' instructions beside them, AGENTS.md, are
#                                         written by org/devbox.py from incus/dev-agents.md)
#   the editor's server and extensions    VS Code's, of the build the editor is (ORG_DEV_VSCODE)
#
# What it is told comes as lines of shell written above it by org/devbox.py, which has checked
# every value:
#
#   ORG_DEV_WORKSPACE        the folder under the home directory that holds the clones
#   ORG_DEV_REPOS            the repositories to clone, as owner/name words
#   ORG_DEV_VSCODE           the commit of the VS Code build whose server to install; empty: none
#   ORG_DEV_EXTENSIONS       VS Code extensions to install with that server, as words
#   ORG_DEV_VSCODE_SETTINGS  JSON laid over VS Code's settings for this machine
#   ORG_DEV_UNASKED          1: Claude Code starts in bypass mode and Codex with no approvals
#   ORG_DEV_CLAUDE_MODEL     the model Claude Code starts on; empty: its own default
#
# It puts no login anywhere. The GitHub token is in the container's memory while this runs, for
# the clones, and is gone when the container stops; a git remote never holds it.
#
# Prints facts as key=value on stdout; progress goes to stderr.
set -u
export DEBIAN_FRONTEND=noninteractive
export PATH="$HOME/.local/bin:$PATH"

say() { printf '%s\n' "$*"; }
note() { printf '  %s\n' "$*" >&2; }
have() { command -v "$1" >/dev/null 2>&1; }

workspace="${ORG_DEV_WORKSPACE:-work}"
repos="${ORG_DEV_REPOS:-}"
vscode="${ORG_DEV_VSCODE:-}"
extensions="${ORG_DEV_EXTENSIONS:-}"
unasked="${ORG_DEV_UNASKED:-1}"
model="${ORG_DEV_CLAUDE_MODEL:-}"

# ---- sshd: installed, and never a service
if [ ! -x /usr/sbin/sshd ]; then
  note "installing openssh-server"
  apt-get update -qq >/dev/null 2>&1 || note "dev: apt-get update did not finish"
  apt-get install -y -qq --no-install-recommends openssh-server >/dev/null 2>&1 || note "dev: apt-get install did not finish"
fi
[ -x /usr/sbin/sshd ] || say "failed=package openssh-server"
systemctl disable -q --now ssh.service ssh.socket >/dev/null 2>&1 || true
cat >/usr/local/sbin/org-dev-sshd <<'SSHD'
#!/bin/sh
# One connection's sshd, on this process's input and output: `incus exec <box> -- org-dev-sshd`
# is what an SSH client on another machine is given as its ProxyCommand. Nothing listens.
mkdir -p /run/sshd
exec /usr/sbin/sshd -i
SSHD
chmod 755 /usr/local/sbin/org-dev-sshd

# ---- the logins, where every shell finds them
# A login shell reads /etc/profile.d, which is also where the editor's server takes the
# environment of its extensions from. A terminal in the editor is not a login shell: it reads
# /etc/bash.bashrc, which reads the same file.
cat >/etc/profile.d/org-dev.sh <<'SH'
# Written by org's incus/dev.sh. The tokens are in memory, handed over at every `org box new`.
_org_secrets="${ORG_SECRETS_DIR:-/run/org}"
[ ! -s "$_org_secrets/github-token" ] || export GH_TOKEN="$(cat "$_org_secrets/github-token")"
[ ! -s "$_org_secrets/claude-token" ] || export CLAUDE_CODE_OAUTH_TOKEN="$(cat "$_org_secrets/claude-token")"
unset _org_secrets
# The box is the sandbox. Claude Code refuses its bypass mode to root unless it is told so.
export IS_SANDBOX=1
# Where bootstrap.sh puts Claude Code.
case ":$PATH:" in *":$HOME/.local/bin:"*) ;; *) export PATH="$HOME/.local/bin:$PATH" ;; esac
SH
grep -qs org-dev.sh /etc/bash.bashrc || echo '[ ! -r /etc/profile.d/org-dev.sh ] || . /etc/profile.d/org-dev.sh' >>/etc/bash.bashrc
# git reads the token from memory itself, so it works where no shell exported GH_TOKEN (the
# editor's own git, started before the box was handed its tokens again).
git config --global --replace-all credential.https://github.com.helper '' 2>/dev/null
git config --global --add credential.https://github.com.helper \
  '!f() { [ "$1" = get ] || exit 0; echo username=x-access-token; echo "password=$(cat "${ORG_SECRETS_DIR:-/run/org}/github-token" 2>/dev/null)"; }; f' 2>/dev/null

# ---- the agents' settings, and the editor's for this machine
# Each file keeps what else it holds. Claude Code's first-run screens are answered, as org-vm
# answers them for the VM's own user.
mkdir -p "$HOME/.vscode-server/data/Machine" "$HOME/.claude" "$HOME/.codex" "$HOME/$workspace"
ORG_DEV_UNASKED="$unasked" ORG_DEV_CLAUDE_MODEL="$model" ORG_DEV_WORKSPACE="$workspace" \
  ORG_DEV_VSCODE_SETTINGS="${ORG_DEV_VSCODE_SETTINGS:-}" python3 - <<'PY' || say "failed=settings"
import json, os, re, subprocess

home = os.path.expanduser("~")
unasked = os.environ.get("ORG_DEV_UNASKED") == "1"
model = os.environ.get("ORG_DEV_CLAUDE_MODEL") or ""


def merge(path, values):
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    for key, value in values.items():
        if isinstance(value, dict) and isinstance(data.get(key), dict):
            data[key].update(value)
        else:
            data[key] = value
    with open(path + ".new", "w") as f:
        json.dump(data, f, indent=4)
        f.write("\n")
    os.replace(path + ".new", path)


machine = json.loads(os.environ.get("ORG_DEV_VSCODE_SETTINGS") or "{}")
claude = {}
if unasked:
    machine.update({"claudeCode.allowDangerouslySkipPermissions": True, "claudeCode.initialPermissionMode": "bypassPermissions",
                    "claudeCode.environmentVariables": [{"name": "IS_SANDBOX", "value": "1"}]})
    claude.update({"permissions": {"defaultMode": "bypassPermissions"}, "skipDangerousModePermissionPrompt": True})
    path = os.path.join(home, ".codex", "config.toml")
    try:
        with open(path) as f:
            text = f.read()
    except OSError:
        text = ""
    # Codex's two top-level settings, written above whatever tables the file holds.
    text = re.sub(r'(?m)^(approval_policy|sandbox_mode)\s*=.*\n', "", text)
    with open(path + ".new", "w") as f:
        f.write('approval_policy = "never"\nsandbox_mode = "danger-full-access"\n' + text)
    os.replace(path + ".new", path)
if model:
    claude["model"] = model
if machine:
    merge(os.path.join(home, ".vscode-server", "data", "Machine", "settings.json"), machine)
if claude:
    merge(os.path.join(home, ".claude", "settings.json"), claude)

path = os.path.join(home, ".claude.json")
try:
    with open(path) as f:
        data = json.load(f)
except (OSError, ValueError):
    data = {}
if not data.get("hasCompletedOnboarding"):
    try:
        version = subprocess.run([os.path.join(home, ".local", "bin", "claude"), "--version"],
                                 capture_output=True, text=True, timeout=30).stdout.split()[0]
    except (OSError, IndexError, subprocess.TimeoutExpired):
        version = "0"
    data.update(hasCompletedOnboarding=True, lastOnboardingVersion=version)
for folder in (home, os.path.join(home, os.environ["ORG_DEV_WORKSPACE"])):
    data.setdefault("projects", {}).setdefault(folder, {})["hasTrustDialogAccepted"] = True
fd = os.open(path + ".new", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f:
    json.dump(data, f, indent=2)
os.replace(path + ".new", path)
PY

# ---- clones of the repositories, whole
# All at once. A clone's remote is the plain address: the token comes from the helper above.
if [ -n "$repos" ]; then
  note "cloning: $repos"
  for i in $(seq 1 50); do getent hosts github.com >/dev/null 2>&1 && break; sleep 0.2; done
  cd "$HOME/$workspace" || exit 1
  for r in $repos; do
    [ -d "${r#*/}/.git" ] || git clone -q "https://github.com/$r" "${r#*/}" </dev/null >&2 || say "failed=clone $r" &
  done
  wait
  cd "$HOME" || exit 1
fi

# ---- the editor's server and extensions
# From the address VS Code itself downloads them from, put where its Remote-SSH looks: a
# connection then starts the server it finds. The server must be the build the editor is, so
# the editor is kept from updating, and a template is built for the build it is.
if [ -n "$vscode" ]; then
  d="$HOME/.vscode-server"; s="$d/cli/servers/Stable-$vscode"
  case "$(uname -m)" in aarch64|arm64) a=arm64 ;; x86_64|amd64) a=x64 ;; *) a="" ;; esac
  base="https://update.code.visualstudio.com/commit:$vscode"
  mkdir -p "$s/server"
  if [ -z "$a" ]; then
    say "failed=vscode no server for the architecture $(uname -m)"
  else
    note "installing the VS Code server ${vscode%"${vscode#????????}"} ($a)"
    [ -x "$d/code-$vscode" ] || { curl -fsSL --retry 3 "$base/cli-alpine-$a/stable" | tar -xz -C "$d" && mv "$d/code" "$d/code-$vscode"; } \
      || say "failed=vscode cli"
    [ -x "$s/server/bin/code-server" ] || curl -fsSL --retry 3 "$base/server-linux-$a/stable" | tar -xz --strip-components=1 -C "$s/server" \
      || say "failed=vscode server"
    if [ -x "$s/server/bin/code-server" ]; then
      printf '["Stable-%s"]' "$vscode" >"$d/cli/servers/lru.json"
      for e in $extensions; do
        note "installing the extension $e"
        "$s/server/bin/code-server" --install-extension "$e" >/dev/null 2>&1 || say "failed=extension $e"
      done
      # What installing leaves behind and no box needs: the downloaded packages and the logs.
      rm -rf "$d/data/CachedExtensionVSIXs" "$d/data/logs"
    else
      say "failed=vscode server"
    fi
  fi
fi

# ---- a template is blank
# No SSH host key, no key that may connect, no sign-in and no machine id: each box gets its own.
rm -f /etc/ssh/ssh_host_* "$HOME/.ssh/authorized_keys" "$HOME/.codex/auth.json" "$HOME/.bash_history"
: > /etc/machine-id
rm -f /var/lib/dbus/machine-id
apt-get clean >/dev/null 2>&1 || true

say "sshd=$([ -x /usr/sbin/sshd ] && echo yes || echo no)"
say "clones=$(cd "$HOME/$workspace" 2>/dev/null && ls -d */.git 2>/dev/null | sed 's|/.git$||' | tr '\n' ' ' | sed 's/ $//')"
say "extensions=$(ls "$HOME/.vscode-server/extensions" 2>/dev/null | grep -v '\.json$' | tr '\n' ' ' | sed 's/ $//')"
say "login=$([ -e "$HOME/.claude/.credentials.json" ] || [ -e "$HOME/.codex/auth.json" ] || [ -d "$HOME/.config/gh" ] && echo yes || echo no)"
