"""V2b : liste de blocage par Exit Node (PostgreSQL réel, horloge contrôlée).

Qui est dans la liste, mode effectif (interrupteur général × mode du noeud), plafond et libération,
retrait immédiat au paiement, historique append-only, route agent signée HMAC, commandes d'administration.
"""
import json
import os
import pathlib
import random
import subprocess
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker

from app.api import agent as agent_api
from app.api.agent_deps import get_agent_networks, get_nonce_cache, get_peer_ip
from app.api.deps import get_clock
from app.core.agent_protocol import NonceCache, build_headers
from app.core.config import get_settings
from app.core.security import hash_password
from app.db.session import get_db
from app.domain.clock import FixedClock
from app.main import create_app
from app.models.infra import ExitNode
from app.schemas.agent import BatchIn
from app.services import agent_admin
from app.services import blocklist as bl
from app.services import protected as protected_svc
from app.services import quarantine as quarantine_svc
from app.services.agent_auth import AgentContext
from app.services.ingest import ingest_batch

URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="TEST_DATABASE_URL non défini")
BACKEND = pathlib.Path(__file__).resolve().parent.parent
PASSWORD = "correct-horse-battery"
HASH = hash_password(PASSWORD)
NOW = datetime(2040, 1, 1, 12, 0, tzinfo=timezone.utc)
IP = "100.99.61.87"
PATH = "/api/agent/blocklist"


def alembic(*args: str) -> None:
    env = {**os.environ, "DATABASE_URL": URL}
    try:
        subprocess.run(["alembic", *args], cwd=BACKEND, env=env, check=True, capture_output=True, text=True)
    except subprocess.CalledProcessError as exc:
        pytest.fail(f"alembic {' '.join(args)} a échoué:\n{exc.stderr}")


@pytest.fixture(scope="module")
def engine():
    alembic("downgrade", "base")
    alembic("upgrade", "head")
    eng = create_engine(URL)
    yield eng
    eng.dispose()
    alembic("downgrade", "base")


@pytest.fixture
def ag(engine):
    maker = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    def override():
        db = maker()
        try:
            yield db
        finally:
            db.close()

    clk = [NOW]
    cache = NonceCache()
    app = create_app()
    app.dependency_overrides[get_db] = override
    app.dependency_overrides[get_clock] = lambda: FixedClock(clk[0])
    app.dependency_overrides[get_nonce_cache] = lambda: cache
    app.dependency_overrides[get_peer_ip] = lambda: IP
    app.dependency_overrides[get_agent_networks] = lambda: [IP]
    name, other = f"n-{uuid.uuid4().hex[:8]}", f"o-{uuid.uuid4().hex[:8]}"
    with maker() as db:
        key_id, secret = agent_admin.create_agent(db, name=name, ip=IP, rotate=False, now=NOW)
        agent_admin.create_agent(db, name=other, ip="100.85.214.5", rotate=False, now=NOW)
    with engine.connect() as c:
        ids = dict(c.execute(text("SELECT name, id FROM exit_nodes WHERE name IN (:a, :b)"), {"a": name, "b": other}).all())
    with TestClient(app, base_url="https://testserver", headers={"Origin": "https://testserver"}) as c:
        email = f"{uuid.uuid4().hex[:10]}@example.test"
        with engine.begin() as conn:
            admin_id = conn.execute(
                text("INSERT INTO admin_users (email, password_hash) VALUES (:e, :h) RETURNING id"),
                {"e": email, "h": HASH}).scalar_one()
        r = c.post("/api/auth/login", json={"email": email, "password": PASSWORD})
        assert r.status_code == 200
        ns = SimpleNamespace(c=c, h={"X-CSRF-Token": r.json()["csrf_token"]}, maker=maker, engine=engine, clk=clk,
                             name=name, node_id=ids[name], other=other, other_id=ids[other], admin_id=admin_id,
                             key_id=key_id, secret=secret)
        ns.plans = {p["code"]: p["id"] for p in c.get("/api/plans").json()}
        ns.methods = {m["code"]: m["id"] for m in c.get("/api/payment-methods").json()}
        yield ns


# ------------------------------------------------------------------- aides

def login() -> str:
    return f"user-{uuid.uuid4().hex[:8]}@example.test"


def obs(lg, uid=None):
    return {
        "src_ip": f"100.{random.randint(64, 127)}.{random.randint(0, 255)}.{random.randint(1, 254)}",
        "total_flows": 10, "recent_flows": 8, "recent_replied_flows": 6, "unknown_age_flows": 1, "new_flows": 2,
        "active_window": True, "consecutive_active_windows": 2, "active_confirmed": True,
        "identity_status": "RESOLVED", "identity_technical_error": False,
        "identity": {"login_name": lg, "tailscale_user_id": uid or random.randint(1000, 999999),
                     "stable_id": "n" + uuid.uuid4().hex[:8], "is_sharee": True},
        "peer": None,
    }


def ingest(ag, logins, node=None):
    node_id, name = (ag.node_id, ag.name) if node is None else (ag.other_id, ag.other)
    now = ag.clk[0]
    batch = BatchIn.model_validate({
        "batch_id": str(uuid.uuid4()), "schema": 1,
        "sampled_at": (now - timedelta(seconds=60)).isoformat().replace("+00:00", "Z"),
        "window_seconds": 60, "conntrack_ok": True, "status_ok": True, "whois_ok": True,
        "observations": [obs(lg) for lg in logins]})
    ctx = AgentContext(exit_node_id=node_id, exit_node_name=name, key_id="agt_test", body=b"", now=now.timestamp())
    with ag.maker() as db:
        ingest_batch(db, ctx, FixedClock(now), batch)


def heartbeat(ag, node_id=None):
    with ag.engine.begin() as c:
        c.execute(text(
            "INSERT INTO agent_heartbeats (exit_node_id, received_at, agent_version, protocol_version, conntrack_ok, "
            "status_ok, whois_ok, bytes_available, spool_depth) VALUES (:n, :t, 'test', 1, true, true, true, false, 0)"),
            {"n": node_id or ag.node_id, "t": ag.clk[0]})


def reconcile(ag):
    heartbeat(ag)
    heartbeat(ag, ag.other_id)
    with ag.maker() as db:
        return quarantine_svc.reconcile(db, FixedClock(ag.clk[0]))


def member_with(ag, lg):
    previous = ag.clk[0]
    m = ag.c.post("/api/members", json={"full_name": f"Client {lg[:13]}"}, headers=ag.h).json()["id"]
    assert ag.c.post(f"/api/members/{m}/identities", json={"login_name": lg}, headers=ag.h).status_code == 201
    r = ag.c.post("/api/subscriptions", json={"member_id": m, "plan_id": ag.plans["M1"],
                                             "payment": {"payment_method_id": ag.methods["CASH"]}}, headers=ag.h)
    assert r.status_code == 201, r.text
    ag.clk[0] = previous
    return m


def renew(ag, member_id):
    r = ag.c.post("/api/subscriptions", json={"member_id": member_id, "plan_id": ag.plans["M1"],
                                             "payment": {"payment_method_id": ag.methods["CASH"]}}, headers=ag.h)
    assert r.status_code == 201, r.text


def lapsed(ag, n=1, node=None):
    """n membres dont l'abonnement a expiré, actifs sur le noeud, bloqués (en décision) par le réconciliateur."""
    logins = [login() for _ in range(n)]
    start = ag.clk[0]
    members = {lg: member_with(ag, lg) for lg in logins}
    ag.clk[0] = start + timedelta(days=40)                   # expiré, grâce terminée
    ingest(ag, logins, node)
    reconcile(ag)                                            # dossier PENDING
    ag.clk[0] = start + timedelta(days=41)
    ingest(ag, logins, node)
    reconcile(ag)                                            # 24 h écoulées : EXPIRED + WOULD_BLOCK
    return logins, members


def unknown_blocked(ag):
    lg = login()
    ingest(ag, [lg])
    reconcile(ag)
    ag.clk[0] = ag.clk[0] + timedelta(hours=24)
    ingest(ag, [lg])
    reconcile(ag)
    return lg


def node(db, ag, other=False) -> ExitNode:
    return db.get(ExitNode, ag.other_id if other else ag.node_id)


def serve(ag, *, enforcer=False, max_new=5, other=False):
    with ag.maker() as db:
        out = bl.serve(db, FixedClock(ag.clk[0]), node(db, ag, other), enforcer_enabled=enforcer, max_new=max_new)
        db.commit()
        return out


def set_mode(ag, mode, *, enforcer=True):
    with ag.maker() as db:
        bl.set_mode(db, node(db, ag), mode, enforcer_enabled=enforcer)
        db.commit()


def logins_of(served):
    return sorted(e.login_name for e in served.entries)


def rows(ag, sql, **params):
    with ag.engine.connect() as c:
        return c.execute(text(sql), params).all()


def versions(ag, node_id=None):
    return rows(ag, "SELECT status, mode, jsonb_array_length(entries), added, removed FROM blocklist_versions "
                    "WHERE exit_node_id = :n ORDER BY id", n=node_id or ag.node_id)


def audit(ag, action):
    return rows(ag, "SELECT details FROM audit_logs WHERE action = :a AND entity_id = :n ORDER BY id",
                a=action, n=str(ag.node_id))


# ------------------------------------------------------------- qui est dans la liste

def test_a_lapsed_member_is_listed_with_its_tailscale_user_id(ag):
    [lg], _ = lapsed(ag)
    out = serve(ag)
    assert logins_of(out) == [lg] and out.entries[0].tailscale_user_id is not None
    assert out.mode == "simulate" and not out.held


def test_unknown_identities_stay_simulated_only(ag):
    """Décision V2b : seules les personnes identifiées dont l'abonnement est expiré sont bloquées."""
    lg = unknown_blocked(ag)
    assert rows(ag, "SELECT d.decision FROM enforcement_decisions d JOIN exit_node_identities i "
                    "ON i.id = d.exit_node_identity_id WHERE i.login_name = :l", l=lg) == [("WOULD_BLOCK",)]
    assert lg not in logins_of(serve(ag, enforcer=True))


def test_paying_removes_the_login_at_the_next_request_without_waiting_for_the_reconciler(ag):
    [lg], members = lapsed(ag)
    assert logins_of(serve(ag)) == [lg]
    renew(ag, members[lg])
    assert logins_of(serve(ag)) == []                        # aucun passage du réconciliateur entre les deux


def test_a_protected_identity_is_never_listed(ag):
    [lg], _ = lapsed(ag)
    with ag.maker() as db:
        protected_svc.add_protected(db, login=lg, reason=None, admin_id=None, label="cli")
    assert logins_of(serve(ag, enforcer=True)) == []


def test_lists_are_per_exit_node(ag):
    [lg], _ = lapsed(ag, node="other")
    assert logins_of(serve(ag, other=True)) == [lg]
    assert logins_of(serve(ag)) == []                        # jamais vu sur ce noeud


def test_an_identity_still_waiting_its_24_hours_is_not_listed(ag):
    lg = login()
    member_with(ag, lg)
    ag.clk[0] = NOW + timedelta(days=40)
    ingest(ag, [lg])
    reconcile(ag)                                            # PENDING seulement
    assert logins_of(serve(ag, enforcer=True)) == []


# ------------------------------------------------------------- mode effectif

@pytest.mark.parametrize("enforcer,mode,expected", [
    (False, "simulate", "simulate"), (False, "enforce", "simulate"),
    (True, "simulate", "simulate"), (True, "enforce", "enforce"),
])
def test_both_keys_are_needed_to_enforce(ag, enforcer, mode, expected):
    with ag.engine.begin() as c:
        c.execute(text("UPDATE exit_nodes SET blocking_mode = :m WHERE id = :n"), {"m": mode, "n": ag.node_id})
    assert serve(ag, enforcer=enforcer).mode == expected


def test_existing_nodes_default_to_simulate_and_switching_one_leaves_the_other(ag):
    assert rows(ag, "SELECT blocking_mode FROM exit_nodes WHERE id IN (:a, :b)", a=ag.node_id, b=ag.other_id) \
        == [("simulate",), ("simulate",)]
    set_mode(ag, "enforce")
    assert serve(ag, enforcer=True).mode == "enforce"
    assert serve(ag, enforcer=True, other=True).mode == "simulate"


def test_enforce_is_refused_while_the_master_switch_is_off(ag):
    with ag.maker() as db, pytest.raises(bl.BlocklistError):
        bl.set_mode(db, node(db, ag), "enforce", enforcer_enabled=False)
    assert rows(ag, "SELECT blocking_mode FROM exit_nodes WHERE id = :n", n=ag.node_id) == [("simulate",)]


def test_mode_changes_are_audited_and_simulate_is_always_allowed(ag):
    set_mode(ag, "enforce")
    set_mode(ag, "simulate", enforcer=False)                 # coupure d'urgence, même interrupteur éteint
    assert [(d["from"], d["to"]) for (d,) in audit(ag, "exit_node.blocking_mode_changed")] == [
        ("simulate", "enforce"), ("enforce", "simulate")]


# ------------------------------------------------------------- plafond

def test_up_to_the_cap_is_served_directly_in_enforce(ag):
    logins, _ = lapsed(ag, n=5)
    set_mode(ag, "enforce")
    out = serve(ag, enforcer=True)
    assert logins_of(out) == sorted(logins) and not out.held


def test_more_than_the_cap_is_held_then_released(ag):
    logins, members = lapsed(ag, n=6)
    set_mode(ag, "enforce")
    out = serve(ag, enforcer=True)
    assert out.held and out.entries == [] and len(out.withheld) == 6
    assert serve(ag, enforcer=True).held                     # toujours retenue, sans nouvelle ligne
    assert [v[0] for v in versions(ag) if v[1] == "enforce"] == ["served", "held"]
    assert rows(ag, "SELECT blocklist_hold_since IS NOT NULL FROM exit_nodes WHERE id = :n", n=ag.node_id) == [(True,)]
    assert len(audit(ag, "blocklist.held")) == 1

    renew(ag, members[logins[0]])                            # un retrait pendant la retenue
    with ag.maker() as db:
        released = bl.release(db, FixedClock(ag.clk[0]), node(db, ag), enforcer_enabled=True)
        db.commit()
    assert sorted(e.login_name for e in released) == sorted(logins[1:])
    out = serve(ag, enforcer=True)
    assert not out.held and logins_of(out) == sorted(logins[1:])
    assert rows(ag, "SELECT blocklist_hold_since FROM exit_nodes WHERE id = :n", n=ag.node_id) == [(None,)]
    assert len(audit(ag, "blocklist.released")) == 1


def test_removals_still_go_through_while_additions_are_held(ag):
    first, members = lapsed(ag, n=2)
    set_mode(ag, "enforce")
    assert logins_of(serve(ag, enforcer=True)) == sorted(first)
    more, _ = lapsed(ag, n=6)
    renew(ag, members[first[0]])
    out = serve(ag, enforcer=True)
    assert out.held and logins_of(out) == [first[1]]          # le payeur est débloqué, les 6 nouveaux retenus


def test_the_cap_does_not_apply_in_simulate(ag):
    logins, _ = lapsed(ag, n=7)
    out = serve(ag)
    assert not out.held and logins_of(out) == sorted(logins)


def test_switching_to_enforce_starts_from_an_empty_list_so_the_cap_applies(ag):
    lapsed(ag, n=6)
    assert len(serve(ag).entries) == 6                       # en simulation : 6
    set_mode(ag, "enforce")
    assert serve(ag, enforcer=True).held                     # la bascule ne bloque pas 6 personnes d'un coup


def test_release_without_a_hold_is_refused(ag):
    with ag.maker() as db, pytest.raises(bl.BlocklistError):
        bl.release(db, FixedClock(ag.clk[0]), node(db, ag), enforcer_enabled=True)


# ------------------------------------------------------------- historique

def test_a_new_version_is_recorded_only_when_the_list_changes(ag):
    lapsed(ag)
    serve(ag)
    serve(ag)
    serve(ag)
    assert versions(ag) == [("served", "simulate", 1, 1, 0)]
    [(details,)] = audit(ag, "blocklist.changed")
    assert details["added"] == 1 and len(details["added_logins"]) == 1


def test_blocklist_versions_are_append_only(ag):
    lapsed(ag)
    serve(ag)
    for sql in ("UPDATE blocklist_versions SET status = 'released'", "DELETE FROM blocklist_versions",
                "TRUNCATE blocklist_versions"):
        with pytest.raises(DBAPIError):
            with ag.engine.begin() as c:
                c.execute(text(sql))


def test_the_version_depends_on_mode_and_entries_only():
    a, b = bl.Entry("a@x.y", 1), bl.Entry("b@x.y", 2)
    assert bl.version_of("simulate", [a, b]) == bl.version_of("simulate", [b, a])
    assert bl.version_of("simulate", [a]) != bl.version_of("enforce", [a])
    assert len(bl.version_of("enforce", [])) == 64


# ------------------------------------------------------------- route de l'agent (HMAC)

def post(ag, payload):
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    h = build_headers(ag.key_id, bytes.fromhex(ag.secret), "POST", PATH, body, now=ag.clk[0].timestamp())
    return ag.c.post(PATH, content=body, headers=h)


def test_the_agent_receives_its_list_and_its_report_is_recorded(ag):
    [lg], _ = lapsed(ag)
    r = post(ag, {"schema": 1})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["mode"] == "simulate" and body["held"] is False and len(body["version"]) == 64
    assert [e["login_name"] for e in body["entries"]] == [lg]
    assert set(body) == {"mode", "version", "entries", "held", "generated_at"}

    r = post(ag, {"schema": 1, "applied_version": body["version"], "applied_mode": "simulate", "applied_count": 1})
    assert r.status_code == 200
    assert rows(ag, "SELECT blocklist_applied_version, blocklist_applied_mode, blocklist_applied_count, "
                    "blocklist_reported_at FROM exit_nodes WHERE id = :n", n=ag.node_id) == [
        (body["version"], "simulate", 1, ag.clk[0])]
    assert [d["version"] for (d,) in audit(ag, "blocklist.applied")] == [body["version"]]


def test_the_route_follows_the_master_switch(ag, monkeypatch):
    set_mode(ag, "enforce")
    assert post(ag, {"schema": 1}).json()["mode"] == "simulate"            # ENFORCER_ENABLED=false
    monkeypatch.setattr(agent_api, "get_settings", lambda: get_settings().model_copy(update={"enforcer_enabled": True}))
    assert post(ag, {"schema": 1}).json()["mode"] == "enforce"


def test_agent_errors_are_categories_and_audited(ag):
    assert post(ag, {"schema": 1, "error": "nft_failed"}).status_code == 200
    assert post(ag, {"schema": 1}).status_code == 200
    assert len(audit(ag, "blocklist.error")) == 1 and len(audit(ag, "blocklist.error_cleared")) == 1
    assert post(ag, {"schema": 1, "error": "texte libre avec espaces"}).status_code == 422


@pytest.mark.parametrize("payload", [
    {"schema": 2}, {}, {"schema": "1"}, {"schema": 1, "extra": True}, {"schema": 1, "applied_version": "XYZ"},
    {"schema": 1, "applied_mode": "block"}, {"schema": 1, "applied_count": -1}, b"not json",
])
def test_invalid_requests_are_refused(ag, payload):
    assert post(ag, payload).status_code == 422


def test_unsigned_or_tampered_requests_are_refused(ag):
    assert ag.c.post(PATH, content=b'{"schema": 1}').status_code == 401
    body = b'{"schema": 1}'
    h = build_headers(ag.key_id, bytes.fromhex(ag.secret), "POST", PATH, body, now=ag.clk[0].timestamp())
    assert ag.c.post(PATH, content=b'{"schema": 2}', headers=h).status_code == 401


def test_health_details_reports_each_node_mode(ag):
    set_mode(ag, "enforce")
    nodes = {n["name"]: n for n in ag.c.get("/api/health/details").json()["exit_nodes"]}
    assert nodes[ag.name] == {"name": ag.name, "blocking_mode": "enforce", "effective_mode": "simulate"}
    assert nodes[ag.other]["blocking_mode"] == "simulate"


# ------------------------------------------------------------- commandes d'administration

def cli(ag, *args, enforcer=False, stdin=""):
    env = {**os.environ, "DATABASE_URL": URL, "ENFORCER_ENABLED": "true" if enforcer else "false"}
    p = subprocess.run(["python3", "-m", "app.cli", *args], cwd=BACKEND, env=env, capture_output=True, text=True,
                       input=stdin, timeout=60)
    return p.returncode, p.stdout + p.stderr


def test_cli_enforce_needs_the_master_switch_and_the_typed_confirmation(ag):
    rc, out = cli(ag, "blocking-mode", "--node", ag.name, "--mode", "enforce", enforcer=False)
    assert rc != 0 and "ENFORCER_ENABLED=false" in out
    rc, out = cli(ag, "blocking-mode", "--node", ag.name, "--mode", "enforce", enforcer=True)   # pas de terminal
    assert rc != 0 and "Annulé" in out
    rc, out = cli(ag, "blocking-mode", "--node", ag.name, "--mode", "enforce", "--confirmation", "oui", enforcer=True)
    assert rc != 0
    assert rows(ag, "SELECT blocking_mode FROM exit_nodes WHERE id = :n", n=ag.node_id) == [("simulate",)]
    rc, out = cli(ag, "blocking-mode", "--node", ag.name, "--mode", "enforce", "--confirmation", "ACTIVER",
                  enforcer=True)
    assert rc == 0 and "simulate → enforce" in out
    rc, out = cli(ag, "blocking-mode", "--node", ag.name, "--mode", "simulate")                  # sans question
    assert rc == 0 and "enforce → simulate" in out


def test_cli_show_and_release(ag):
    ag.clk[0] = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(days=41, minutes=1)   # la CLI lit l'heure réelle
    logins, _ = lapsed(ag, n=6)
    set_mode(ag, "enforce")
    rc, out = cli(ag, "blocking-mode", "--node", ag.name, "--mode", "enforce", enforcer=True)
    assert rc == 0                                           # déjà en enforce : aucune confirmation
    with ag.maker() as db:
        bl.serve(db, FixedClock(datetime.now(timezone.utc)), node(db, ag), enforcer_enabled=True, max_new=5)
        db.commit()
    rc, out = cli(ag, "blocklist", "show", "--node", ag.name, enforcer=True)
    assert rc == 0 and "RETENUE" in out and all(lg in out for lg in logins)
    rc, out = cli(ag, "blocklist", "release", "--node", ag.name, enforcer=True)                  # pas de terminal
    assert rc != 0 and "Annulé" in out
    rc, out = cli(ag, "blocklist", "release", "--node", ag.name, "--confirmation", "LIBERER", enforcer=True)
    assert rc == 0 and "Libérée" in out
    rc, out = cli(ag, "blocklist", "show", "--node", "inconnu")
    assert rc != 0 and "Exit Node inconnu" in out
