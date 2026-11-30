"""V2c — blocage de bout en bout : l'agent RÉEL applique la liste servie par le backend RÉEL.

    agent (processus réel)                       backend uvicorn réel + PostgreSQL migré
      ├─ tailscale status / whois / conntrack ─► (factices : deux appareils d'un membre expiré, un autre client)
      ├─ POST /api/agent/blocklist (HMAC) ─────► liste calculée en direct
      └─ `sudo -n /usr/bin/python3 -I …/nft_helper.py apply|clear`  (faux sudo : enregistre la demande)

Le vrai nftables est testé à part (agent/tests/test_nft_helper.py, espace réseau isolé).
Seul raccourci : les 24 h de quarantaine sont simulées en reculant les dates du dossier en base.
"""
import json
import re
import subprocess
import sys
from datetime import date, timedelta

import pytest
from sqlalchemy import text

from agent_harness import Admin, Device, FakeExitNode, cli, create_agent, run_agent
from conftest import BACKEND, SKIP, Backend, free_port

pytestmark = SKIP

NODE = "exit-e2e-v2c"
ALICE, ALICE_ID = "alice-v2c@example.test", 7101
BOB, BOB_ID = "bob-v2c@example.test", 7102
ALICE_IPS = ["100.71.0.11", "100.71.0.12"]
BOB_IP = "100.71.0.21"
HELPER_TAIL = ["/usr/bin/python3", "-I"]


@pytest.fixture(scope="module")
def host():
    node = FakeExitNode()
    node.configure([
        Device(ALICE_IPS[0], login=ALICE, user_id=ALICE_ID, stable_id="nAlice1", hostname="tel", flows=5),
        Device(ALICE_IPS[1], login=ALICE, user_id=ALICE_ID, stable_id="nAlice2", hostname="pc", flows=5),
        Device(BOB_IP, login=BOB, user_id=BOB_ID, stable_id="nBob1", hostname="bob", flows=5),
    ])
    yield node
    node.close()


@pytest.fixture(scope="module")
def world(stack, host):
    agent = create_agent(stack, host, NODE, "100.99.61.87")
    admin = Admin(stack)
    plans = {p["code"]: p["id"] for p in admin.get("/api/plans")}
    methods = {m["code"]: m["id"] for m in admin.get("/api/payment-methods")}
    members = {}
    for login, started in ((ALICE, date.today() - timedelta(days=90)), (BOB, date.today())):
        m = admin.post("/api/members", {"full_name": login.split("@")[0]})["id"]
        admin.post(f"/api/members/{m}/identities", {"login_name": login})
        admin.post("/api/subscriptions", {"member_id": m, "plan_id": plans["M1"], "starts_on": started.isoformat(),
                                          "payment": {"payment_method_id": methods["CASH"]}})
        members[login] = m
    spool = host.base / "state" / "agent.db"
    spool.parent.mkdir()
    return {"agent": agent, "admin": admin, "plans": plans, "methods": methods, "members": members, "spool": spool}


def sql(stack, query, **params):
    with stack["engine"].begin() as c:
        res = c.execute(text(query), params)
        return res.all() if res.returns_rows else res.rowcount


def cycles(host, world, n=2, url=None, config=None):
    args = ["--cycles", str(n), "--interval", "1", "--window", "5", "--quiet", "--spool", str(world["spool"])]
    if config:
        args += ["--config", str(config)]
    res = run_agent(host, world["agent"], *args, url=url)
    assert res.returncode == 0, res.stdout + res.stderr
    return res.stdout


def node_state(stack):
    [row] = sql(stack, "SELECT blocking_mode, blocklist_applied_mode, blocklist_applied_count, blocklist_error, "
                       "blocklist_applied_version FROM exit_nodes WHERE name = :n", n=NODE)
    return row


def applies(host):
    return [sorted(json.loads(c["stdin"])["addresses"]) for c in host.sudo_calls() if c["args"][-1] == "apply"]


@pytest.fixture(scope="module")
def enforcing_backend(stack):
    port = free_port()
    b = Backend({**stack["backend"].env, "ENFORCER_ENABLED": "true"}, port, stack["work"] / "backend-v2c.log").start()
    yield f"http://127.0.0.1:{port}"
    b.stop()


def test_1_alice_is_observed_then_quarantined_and_listed_in_simulation(stack, host, world):
    cycles(host, world, 3)                                            # activité confirmée sur 2 fenêtres
    assert cli(stack, "reconcile").returncode == 0                   # dossier PENDING (abonnement expiré)
    sql(stack, "UPDATE quarantine_records SET started_at = started_at - interval '25 hours', "
               "expires_at = expires_at - interval '25 hours' "
               "WHERE exit_node_identity_id IN (SELECT id FROM exit_node_identities WHERE login_name = :l)", l=ALICE)
    cycles(host, world, 1)
    assert cli(stack, "reconcile").returncode == 0                   # 24 h écoulées : EXPIRED + WOULD_BLOCK
    out = cycles(host, world, 2)
    assert "simulation : bloquerait 1 login(s)" in out
    assert host.sudo_calls() == [], "en simulation, l'assistant root n'est jamais appelé"
    mode, applied_mode, count, error, _ = node_state(stack)
    assert (mode, applied_mode, count, error) == ("simulate", "simulate", 1, None)
    show = cli(stack, "blocklist", "show", "--node", NODE)
    assert ALICE in show.stdout and BOB not in show.stdout.split("À bloquer maintenant")[1]


def test_2_enforce_needs_the_master_switch_then_blocks_alice_devices_only(stack, host, world, enforcing_backend):
    res = cli(stack, "blocking-mode", "--node", NODE, "--mode", "enforce", "--confirmation", "ACTIVER")
    assert res.returncode != 0 and "ENFORCER_ENABLED=false" in (res.stdout + res.stderr)
    env_on = {**stack["backend"].env, "ENFORCER_ENABLED": "true"}
    res = subprocess.run([sys.executable, "-m", "app.cli", "blocking-mode", "--node", NODE, "--mode", "enforce",
                          "--confirmation", "ACTIVER"], cwd=BACKEND, env=env_on, capture_output=True, text=True)
    assert res.returncode == 0, res.stdout + res.stderr

    cycles(host, world, 1)                                            # backend sans interrupteur : simulation
    assert host.sudo_calls() == []

    out = cycles(host, world, 2, url=enforcing_backend)
    assert applies(host) == [sorted(ALICE_IPS)], "les deux appareils d'Alice, pas Bob"
    call = host.sudo_calls()[0]["args"]
    assert call[:3] == ["-n", *HELPER_TAIL] and call[3].endswith("akwaba_agent/enforcer/nft_helper.py")
    assert "blocage RÉEL : 1 login(s), 2 adresse(s)" in out
    assert ALICE not in out and ALICE_IPS[0] not in out, "ni login ni adresse dans le journal de l'agent"
    mode, applied_mode, count, error, version = node_state(stack)
    assert (mode, applied_mode, count, error) == ("enforce", "enforce", 1, None)
    [(served,)] = sql(stack, "SELECT version FROM blocklist_versions v JOIN exit_nodes n ON n.id = v.exit_node_id "
                             "WHERE n.name = :n AND v.status = 'served' AND v.mode = 'enforce' "
                             "ORDER BY v.id DESC LIMIT 1", n=NODE)
    assert version == served


def test_3_backend_down_keeps_blocking_from_the_saved_list(stack, host, world):
    before = len(applies(host))
    out = cycles(host, world, 1, url=f"http://127.0.0.1:{free_port()}")   # rien n'écoute : backend injoignable
    assert len(applies(host)) == before + 1 and applies(host)[-1] == sorted(ALICE_IPS)   # nouveau processus
    assert "ÉCHEC" not in out and "table retirée" not in out


def test_4_enforce_allowed_no_refuses_locally(stack, host, world, enforcing_backend, tmp_path):
    ini = tmp_path / "agent.ini"
    ini.write_text("[agent]\nenforce_allowed = no\n")
    out = cycles(host, world, 1, url=enforcing_backend, config=ini)
    assert host.sudo_calls()[-1]["args"][-1] == "clear", "la table posée est retirée"
    assert "refusé : enforce_allowed = no" in out
    cycles(host, world, 2, url=enforcing_backend, config=ini)        # l'erreur part au rapport du cycle suivant
    assert node_state(stack)[1:4] == ("simulate", 1, "enforce_not_allowed")


def test_5_payment_unblocks_at_the_next_cycle(stack, host, world, enforcing_backend):
    cycles(host, world, 1, url=enforcing_backend)                     # de nouveau autorisé : re-bloque
    assert applies(host)[-1] == sorted(ALICE_IPS)
    world["admin"].post("/api/subscriptions", {"member_id": world["members"][ALICE], "plan_id": world["plans"]["M1"],
                                               "payment": {"payment_method_id": world["methods"]["CASH"]}})
    out = cycles(host, world, 2, url=enforcing_backend)
    assert applies(host)[-1] == [], "le paiement retire Alice sans attendre le réconciliateur"
    assert node_state(stack)[1:3] == ("enforce", 0)
    assert re.search(r"blocage RÉEL : 0 login\(s\)", out)


def test_6_emergency_off_returns_to_simulation(stack, host, world, enforcing_backend):
    res = cli(stack, "blocking-mode", "--node", NODE, "--mode", "simulate")
    assert res.returncode == 0 and "enforce → simulate" in res.stdout
    cycles(host, world, 1, url=enforcing_backend)
    assert host.sudo_calls()[-1]["args"][-1] == "clear"

