"""V2c : étape de blocage de l'agent (Enforcer), avec backend, tailscale status et assistant root factices."""
import json

import pytest

from akwaba_agent.enforcer import blocker as b
from akwaba_agent.peers.status import parse_status

V1, V2 = "1" * 64, "2" * 64
ALICE, BOB = "alice@example.test", "bob@example.test"


def listing(mode="enforce", version=V1, entries=((ALICE, 11),), held=False):
    return {"mode": mode, "version": version, "held": held, "generated_at": 0,
            "entries": [{"login_name": login, "tailscale_user_id": uid} for login, uid in entries]}


def status(*peers, users=None):
    raw = {"Peer": {}, "User": {str(k): {"LoginName": v} for k, v in (users or {11: ALICE, 12: BOB}).items()}}
    for i, (uid, ips) in enumerate(peers):
        raw["Peer"]["nodekey:%d" % i] = {"ID": "n%d" % i, "TailscaleIPs": list(ips), "UserID": uid}
    return parse_status(json.dumps(raw))


class Sender:
    def __init__(self, reply=None):
        self.reply, self.reports = reply, []

    def blocklist(self, report):
        self.reports.append(report)
        if isinstance(self.reply, str):
            return None, self.reply
        return self.reply, None


class Helper:
    def __init__(self):
        self.calls, self.fail = [], None

    def __call__(self, cmd, payload):
        self.calls.append((cmd, payload))
        if self.fail:
            return {"ok": False, "error": self.fail}
        n = len(payload["addresses"]) if payload else 0
        return {"ok": True, "count": n, "excluded": 0}


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def env(tmp_path):
    ns = type("Env", (), {})()
    ns.sender, ns.helper, ns.clock, ns.logs = Sender(listing()), Helper(), Clock(), []
    ns.status = status((11, ["100.70.1.2", "fd7a:115c:a1e0::2"]), (11, ["100.70.1.9"]), (12, ["100.70.1.3"]))
    ns.path = str(tmp_path / "blocklist.json")

    def make(enforce_allowed=True):
        return b.Enforcer(ns.sender, lambda: ns.status, ns.path, enforce_allowed=enforce_allowed,
                          helper=ns.helper, mono=ns.clock, log=ns.logs.append)
    ns.make = make
    return ns


def applied(env):
    return [sorted(p["addresses"]) for c, p in env.helper.calls if c == "apply"]


# ------------------------------------------------------------------ enforce

def test_enforce_blocks_every_device_of_the_listed_login(env):
    e = env.make()
    e.step()
    assert applied(env) == [["100.70.1.2", "100.70.1.9", "fd7a:115c:a1e0::2"]]     # bob (12) épargné
    assert e.report() == {"schema": 1, "applied_version": V1, "applied_mode": "enforce", "applied_count": 1,
                          "error": None}


def test_login_is_matched_when_the_user_id_is_unknown(env):
    env.sender.reply = listing(entries=((ALICE.upper(), None),))
    env.make().step()
    assert applied(env) == [["100.70.1.2", "100.70.1.9", "fd7a:115c:a1e0::2"]]


def test_unchanged_addresses_are_not_reapplied_until_ten_minutes(env):
    e = env.make()
    e.step()
    e.step()
    env.clock.t += 599
    e.step()
    assert len(applied(env)) == 1
    env.clock.t += 2
    e.step()
    assert len(applied(env)) == 2                                     # réparation périodique


def test_a_new_device_of_a_blocked_user_is_blocked_at_the_next_cycle(env):
    e = env.make()
    e.step()
    env.status = status((11, ["100.70.1.2"]), (11, ["100.70.1.44"]), (12, ["100.70.1.3"]))
    e.step()
    assert applied(env)[-1] == ["100.70.1.2", "100.70.1.44"]


def test_payment_removes_the_login_and_its_addresses(env):
    e = env.make()
    e.step()
    env.sender.reply = listing(version=V2, entries=())
    e.step()
    assert applied(env)[-1] == []
    assert e.report()["applied_version"] == V2 and e.report()["applied_count"] == 0


def test_the_report_sent_is_the_previous_cycle_state(env):
    e = env.make()
    e.step()
    e.step()
    assert env.sender.reports[0]["applied_version"] is None
    assert env.sender.reports[1]["applied_version"] == V1 and env.sender.reports[1]["applied_mode"] == "enforce"


def test_helper_failure_keeps_the_previous_table_and_is_reported(env):
    e = env.make()
    env.helper.fail = "nft_failed"
    e.step()
    assert e.report()["error"] == "nft_failed" and e.report()["applied_mode"] is None
    env.helper.fail = None
    e.step()
    assert e.report()["error"] is None and e.report()["applied_mode"] == "enforce"


def test_unreadable_tailscale_status_never_unblocks(env):
    e = env.make()
    e.step()
    env.status = parse_status("pas du json")
    e.step()
    assert len(env.helper.calls) == 1 and e.report()["error"] == "status_failed"


# ------------------------------------------------------------------ simulate / troisième clé

def test_simulate_never_calls_the_helper_and_logs_the_count_once(env):
    env.sender.reply = listing(mode="simulate")
    e = env.make()
    e.step()
    e.step()
    assert env.helper.calls == []
    assert env.logs == ["simulation : bloquerait 1 login(s)"]
    assert e.report()["applied_mode"] == "simulate" and e.report()["error"] is None


def test_switching_back_to_simulate_removes_the_table(env):
    e = env.make()
    e.step()
    env.sender.reply = listing(mode="simulate", version=V2)
    e.step()
    assert env.helper.calls[-1] == ("clear", None)
    e.step()
    assert [c for c, _ in env.helper.calls] == ["apply", "clear"]      # une seule fois


def test_enforce_allowed_no_refuses_whatever_the_backend_says(env):
    e = env.make(enforce_allowed=False)
    e.step()
    assert env.helper.calls == []
    assert e.report()["error"] == "enforce_not_allowed" and e.report()["applied_mode"] == "simulate"
    assert "refusé" in env.logs[-1]


def test_enforce_allowed_is_on_by_default():
    from akwaba_agent.config import Config
    assert Config().enforce_allowed is True


# ------------------------------------------------------------------ backend injoignable, redémarrage

def test_backend_unreachable_keeps_applying_the_last_list(env):
    e = env.make()
    e.step()
    env.sender.reply = "network"
    env.status = status((11, ["100.70.1.2"]), (11, ["100.70.1.50"]))
    e.step()
    assert applied(env)[-1] == ["100.70.1.2", "100.70.1.50"]          # nouvel appareil, même sans backend


def test_after_a_restart_the_saved_list_is_applied_without_the_backend(env):
    env.make().step()
    env.sender.reply = "network"
    env.helper.calls.clear()
    env.make().step()                                                 # nouveau processus
    assert applied(env) == [["100.70.1.2", "100.70.1.9", "fd7a:115c:a1e0::2"]]


def test_after_a_restart_in_simulate_a_previously_posed_table_is_removed(env):
    env.make().step()                                                 # table posée
    env.sender.reply = listing(mode="simulate", version=V2)
    env.helper.calls.clear()
    env.make().step()
    assert env.helper.calls == [("clear", None)]


def test_a_node_that_never_enforced_never_calls_the_helper_even_after_restart(env):
    env.sender.reply = listing(mode="simulate")
    env.make().step()
    env.make().step()
    assert env.helper.calls == []


def test_no_list_ever_received_does_nothing(env):
    env.sender.reply = "network"
    e = env.make()
    e.step()
    assert env.helper.calls == [] and e.report()["applied_mode"] is None


def test_the_state_file_holds_no_address(env):
    env.make().step()
    text = open(env.path).read()
    assert "100.70" not in text and json.loads(text)["table_present"] is True
    assert json.loads(text)["applied"] == {"version": V1, "mode": "enforce", "count": 1}


def test_a_corrupt_state_file_is_ignored(env):
    open(env.path, "w").write("{pas du json")
    env.sender.reply = "network"
    env.make().step()
    assert env.helper.calls == [] and "illisible" in env.logs[0]


# ------------------------------------------------------------------ réponse du backend

@pytest.mark.parametrize("bad", [
    {"mode": "block", "version": V1, "entries": []},
    {"mode": "enforce", "version": "xyz", "entries": []},
    {"mode": "enforce", "version": V1, "entries": "alice"},
    {"mode": "enforce", "version": V1, "entries": [{"login_name": "", "tailscale_user_id": 1}]},
    {"mode": "enforce", "version": V1, "entries": [{"login_name": "a@b", "tailscale_user_id": True}]},
    {"mode": "enforce", "version": V1, "entries": [], "held": "no"},
    ["not", "a", "dict"],
])
def test_an_invalid_response_keeps_the_previous_list(env, bad):
    e = env.make()
    e.step()
    env.sender.reply = bad
    env.status = status((11, ["100.70.1.2"]))
    e.step()
    assert applied(env)[-1] == ["100.70.1.2"]                         # toujours la liste V1
    assert e.report()["applied_version"] == V1


def test_logs_never_contain_logins_or_addresses(env):
    e = env.make()
    e.step()
    env.sender.reply = listing(mode="simulate", version=V2)
    e.step()
    joined = "\n".join(env.logs)
    assert ALICE not in joined and "100.70" not in joined and joined


def test_helper_runner_parses_output_and_categories():
    class P:
        def __init__(self, out):
            self.stdout, self.returncode = out, 0
    seen = []

    def run(cmd, **kw):
        seen.append((cmd, kw["input"]))
        return P('{"ok": true, "count": 2}\n')
    assert b.run_helper("apply", {"addresses": ["100.70.1.2"]}, run) == {"ok": True, "count": 2}
    assert seen[0][0] == ["sudo", "-n", "/usr/bin/python3", "-I", b.HELPER, "apply"]
    assert json.loads(seen[0][1]) == {"addresses": ["100.70.1.2"]}
    assert b.run_helper("clear", None, lambda c, **k: P('{"ok": false, "error": "nft_failed"}')) == \
        {"ok": False, "error": "nft_failed"}
    assert b.run_helper("clear", None, lambda c, **k: P("sudo: a password is required")) == \
        {"ok": False, "error": "helper_failed"}
    assert b.run_helper("clear", None, lambda c, **k: P('{"ok": false, "error": "Texte libre !"}')) == \
        {"ok": False, "error": "helper_failed"}

    def missing(cmd, **kw):
        raise FileNotFoundError
    assert b.run_helper("clear", None, missing) == {"ok": False, "error": "helper_missing"}


def test_helper_path_matches_the_sudoers_rule():
    assert b.HELPER.endswith("/akwaba_agent/enforcer/nft_helper.py")
    from pathlib import Path
    install = (Path(__file__).resolve().parents[2] / "deploy/agent/install.sh").read_text()
    assert 'HELPER="/usr/bin/python3 -I /opt/akwaba-agent/akwaba_agent/enforcer/nft_helper.py"' in install
    assert b.HELPER_PYTHON == "/usr/bin/python3"


def test_the_first_report_after_a_restart_is_the_state_really_in_place(env):
    env.make().step()
    env.sender.reports.clear()
    env.make().step()                                                 # nouveau processus
    first = env.sender.reports[0]
    assert (first["applied_version"], first["applied_mode"], first["applied_count"]) == (V1, "enforce", 1)


def test_a_tampered_applied_state_is_ignored(env):
    env.make().step()
    data = json.load(open(env.path))
    data["applied"] = {"version": "zz", "mode": "enforce", "count": 1}
    json.dump(data, open(env.path, "w"))
    env.sender.reports.clear()
    env.make().step()
    assert env.sender.reports[0]["applied_version"] is None
