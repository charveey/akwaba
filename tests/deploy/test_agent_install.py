"""deploy/agent/install.sh : règle sudoers acceptée par sudo classique ET par sudo-rs (Ubuntu 25.10+).

Les commandes qui modifient le système (useradd, install, cp, rm, chown, chmod, find, systemctl) sont
remplacées par des enregistreurs ; visudo est le vrai (classique ou sudo-rs) quand il est présent.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "deploy/agent/install.sh"
AGENT = ROOT / "agent/akwaba_agent"

CLASSIC = shutil.which("visudo")
SUDO_RS = shutil.which("visudo-rs")

needs_root = pytest.mark.skipif(os.geteuid() != 0, reason="install.sh vérifie qu'il tourne en root")

RECORDER = """#!/bin/sh
echo "$(basename "$0") $*" >> "$LOG"
if [ "$(basename "$0")" = install ]; then
  for last; do :; done
  case "$last" in /etc/sudoers.d/*) for a; do case "$a" in /tmp/*) /bin/cp "$a" "$CAPTURE";; esac; done;; esac
fi
exit 0
"""


def run(tmp_path: Path, visudo: str | None, *args: str):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name in ("useradd", "install", "cp", "rm", "chown", "chmod", "find", "systemctl"):
        (bin_dir / name).write_text(RECORDER)
        (bin_dir / name).chmod(0o755)
    (bin_dir / "conntrack").write_text("#!/bin/sh\nexit 0\n")
    (bin_dir / "conntrack").chmod(0o755)
    if visudo:
        (bin_dir / "visudo").symlink_to(visudo)
    capture = tmp_path / "sudoers"
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin", "LOG": str(tmp_path / "log"), "CAPTURE": str(capture),
        "LC_ALL": "C.UTF-8",
    }
    p = subprocess.run(["sh", str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=60)
    return p.returncode, p.stdout + p.stderr, capture.read_text() if capture.exists() else None


HELPER = "/usr/bin/python3 -I /opt/akwaba-agent/akwaba_agent/enforcer/nft_helper.py"


def rule(tmp_path):
    return (f"akwaba-agent ALL=(root) NOPASSWD: {tmp_path}/bin/conntrack -L -f ipv4, {tmp_path}/bin/conntrack -L -f ipv6, "
            f"{HELPER} apply, {HELPER} clear")


@needs_root
@pytest.mark.skipif(not CLASSIC or "sudo-rs" in os.path.realpath(CLASSIC), reason="visudo classique absent")
def test_classic_sudo_keeps_log_defaults(tmp_path):
    rc, out, sudoers = run(tmp_path, CLASSIC, str(AGENT))
    assert rc == 0, out
    assert sudoers is not None and rule(tmp_path) in sudoers
    assert "!log_allowed" in sudoers and "!requiretty" in sudoers
    assert "sudo-rs" not in out


@needs_root
@pytest.mark.skipif(not SUDO_RS, reason="visudo-rs (paquet sudo-rs) absent")
def test_sudo_rs_gets_same_rule_without_defaults(tmp_path):
    rc, out, sudoers = run(tmp_path, SUDO_RS, str(AGENT))
    assert rc == 0, out
    assert sudoers is not None and sudoers.strip() == rule(tmp_path)   # même règle, rien de plus
    assert "Defaults" not in sudoers
    assert "sudo-rs détecté" in out


@needs_root
@pytest.mark.skipif(not SUDO_RS, reason="visudo-rs (paquet sudo-rs) absent")
def test_invalid_rule_still_aborts(tmp_path):
    """Si même la règle seule est refusée, rien n'est installé dans sudoers.d."""
    fake = tmp_path / "visudo-refuse"
    fake.write_text("#!/bin/sh\necho refus >&2\nexit 1\n")
    fake.chmod(0o755)
    rc, out, sudoers = run(tmp_path, str(fake), str(AGENT))
    assert rc == 1 and "règle sudoers invalide" in out and sudoers is None


@needs_root
def test_wrong_folder_explains_what_is_expected(tmp_path):
    rc, out, _ = run(tmp_path, CLASSIC, str(ROOT / "agent"))     # le dossier parent, erreur faite sur tail0
    assert rc == 1
    assert "celui qui contient __main__.py" in out and "agent/akwaba_agent" in out
    assert "akwaba_agent" in out.split("qui contient :")[1]       # montre ce qu'il a trouvé
    log = tmp_path / "log"
    assert not log.exists()                                       # rien n'a été modifié


@needs_root
@pytest.mark.skipif(os.path.exists("/etc/akwaba-agent"), reason="un vrai agent est installé sur cette machine")
def test_never_block_and_agent_ini_are_installed_when_missing(tmp_path):
    rc, out, _ = run(tmp_path, CLASSIC or SUDO_RS, str(AGENT))
    assert rc == 0, out
    log = (tmp_path / "log").read_text()
    assert "deploy/agent/never-block /etc/akwaba-agent/never-block" in log
    assert "deploy/agent/agent.ini /etc/akwaba-agent/agent.ini" in log


def test_existing_configuration_files_are_never_replaced():
    script = SCRIPT.read_text()
    assert '[ -f /etc/akwaba-agent/agent.ini ] || install' in script
    assert '[ -f /etc/akwaba-agent/never-block ] || install' in script


def test_shipped_never_block_lists_nothing_by_default():
    text = (ROOT / "deploy/agent/never-block").read_text()
    assert [line for line in text.splitlines() if line.split("#", 1)[0].strip()] == []
