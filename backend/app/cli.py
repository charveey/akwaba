"""Administration en ligne de commande. Les mots de passe sont saisis en mode masqué.

    python -m app.cli create-admin --email x@y.z [--name "Nom"]
    python -m app.cli set-password --email x@y.z
    python -m app.cli create-agent --name stray --ip 100.85.214.5 [--rotate]
    python -m app.cli revoke-agent --key-id agt_xxxxxxxxxxxxxxxx
    python -m app.cli protect-identity --login x@y.z [--reason "..."]
    python -m app.cli show-identities
    python -m app.cli reconcile [--plan]
    python -m app.cli blocking-mode --node tail0 --mode simulate|enforce [--confirmation ACTIVER]
    python -m app.cli blocklist show --node tail0
    python -m app.cli blocklist release --node tail0 [--confirmation LIBERER]
"""
import argparse
import getpass
import re
import sys
from datetime import datetime, timezone

from sqlalchemy import select, update

from app.core.security import hash_password
from app.db.session import get_sessionmaker
from app.models.admin import AdminSession, AdminUser
from app.schemas.protected import ProtectedIn
from app.services import agent_admin
from app.services import protected as protected_svc
from app.services.auth import audit

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MIN_LENGTH = 12


def _ask_password() -> str:
    pw = getpass.getpass(f"Mot de passe ({MIN_LENGTH} caractères minimum) : ")
    if len(pw) < MIN_LENGTH:
        sys.exit(f"Refusé : {MIN_LENGTH} caractères minimum.")
    if getpass.getpass("Confirmer : ") != pw:
        sys.exit("Refusé : les deux saisies diffèrent.")
    return pw


def _email(raw: str) -> str:
    email = raw.strip().lower()
    if not EMAIL_RE.match(email):
        sys.exit("Adresse e-mail invalide.")
    return email


def create_admin(email: str, name: str | None) -> None:
    email = _email(email)
    with get_sessionmaker()() as db:
        if db.execute(select(AdminUser).where(AdminUser.email == email)).scalar_one_or_none():
            sys.exit("Cet administrateur existe déjà (utiliser set-password).")
        password = _ask_password()
        user = AdminUser(email=email, display_name=name, password_hash=hash_password(password))
        db.add(user)
        db.flush()
        audit(db, "admin.created", admin_id=user.id, label="cli")
        db.commit()
    print(f"Administrateur créé : {email}")


def set_password(email: str) -> None:
    email = _email(email)
    with get_sessionmaker()() as db:
        user = db.execute(select(AdminUser).where(AdminUser.email == email)).scalar_one_or_none()
        if user is None:
            sys.exit("Administrateur introuvable.")
        user.password_hash = hash_password(_ask_password())
        user.failed_login_count = 0
        user.locked_until = None
        db.execute(
            update(AdminSession)
            .where(AdminSession.admin_user_id == user.id, AdminSession.revoked_at.is_(None))
            .values(revoked_at=datetime.now(timezone.utc))
        )
        audit(db, "admin.password_reset", admin_id=user.id, label="cli")
        db.commit()
    print("Mot de passe modifié. Toutes les sessions ont été révoquées.")


def create_agent(name: str, ip: str, rotate: bool) -> None:
    with get_sessionmaker()() as db:
        try:
            key_id, secret = agent_admin.create_agent(
                db, name=name, ip=ip, rotate=rotate, now=datetime.now(timezone.utc))
        except agent_admin.AgentAdminError as exc:
            sys.exit(f"Refusé : {exc}.")
    # stdout : le secret seul (à envoyer directement dans un fichier 0600). stderr : le reste.
    print(f"key_id = {key_id}", file=sys.stderr)
    print("Le secret est affiché UNE SEULE FOIS, sur la sortie standard.", file=sys.stderr)
    print(secret)


def revoke_agent(key_id: str) -> None:
    with get_sessionmaker()() as db:
        try:
            agent_admin.revoke_agent(db, key_id.strip(), now=datetime.now(timezone.utc))
        except agent_admin.AgentAdminError as exc:
            sys.exit(f"Refusé : {exc}.")
    print("Identifiant révoqué.")


def protect_identity(login: str, reason: str | None) -> None:
    from fastapi import HTTPException
    from pydantic import ValidationError

    try:
        data = ProtectedIn(login_name=login, reason=reason)
    except ValidationError:
        sys.exit("Refusé : login invalide.")
    with get_sessionmaker()() as db:
        try:
            out = protected_svc.add_protected(db, login=data.login_name, reason=data.reason, admin_id=None, label="cli")
        except HTTPException as exc:
            sys.exit(f"Refusé : {exc.detail}.")
    print(f"Identité protégée : {out.login_name} (id {out.id})")


def show_identities() -> None:
    from app.domain.clock import SystemClock
    from app.services import identities as identities_svc

    with get_sessionmaker()() as db:
        page = identities_svc.evaluate_identities(
            db, SystemClock(), verdict=None, active_now=None, q=None, limit=200, offset=0)
    print(f"Évalué à {page.evaluated_at:%Y-%m-%d %H:%M:%S} UTC — actif = confirmé dans les "
          f"{page.recency_seconds // 60} dernières minutes")
    print(f"{'login':40} {'partage':7} {'actif':5} {'verdict':18} {'raison':24} membre")
    for e in page.items:
        print(f"{e.login_name[:40]:40} {'oui' if e.is_sharee else 'non':7} {'oui' if e.active_now else 'non':5} "
              f"{e.verdict:18} {e.reason:24} {e.member.full_name if e.member else '-'}")
    print(f"synthèse : {page.counts} | sources non résolues récentes : {page.unresolved_recent_sources}")


def reconcile_once(plan: bool) -> None:
    from app.domain.clock import SystemClock
    from app.services import quarantine as quarantine_svc

    report = quarantine_svc.run_job(get_sessionmaker(), SystemClock(), apply=not plan)
    if report is None:
        sys.exit("Un autre traitement est en cours.")
    mode = "PLAN (rien n'est écrit)" if plan else "APPLIQUÉ (dry-run : aucune action réseau)"
    print(f"{mode} — évaluées {report.evaluated}, ouvertes {report.opened}, changées {report.changed}, "
          f"blocages simulés {report.blocked}, déblocages simulés {report.unblocked}, "
          f"autorisées auto {report.authorized_auto}, différées (agent) {report.skipped_unhealthy}, "
          f"erreurs {report.errors}")
    if report.anomalies:
        print(f"anomalies : {report.anomalies}")
    for p in report.planned:
        print(f"  {p.kind:6} {p.login_name[:40]:40} {p.from_status or '-':18} -> {p.to_status or '-':18} "
              f"{p.decision or '-':14} {p.reason}")


def purge_once(plan: bool) -> None:
    from app.core.config import get_settings
    from app.domain.clock import SystemClock
    from app.services import purge as purge_svc

    s = get_settings()
    retention = purge_svc.Retention(
        heartbeats_days=s.retention_heartbeats_days, job_runs_days=s.retention_job_runs_days,
        observations_days=s.retention_observations_days, sessions_days=s.retention_sessions_days)
    report = purge_svc.run_purge_job(get_sessionmaker(), SystemClock(), retention=retention,
                                     batch_size=s.purge_batch_size, apply=not plan)
    if report is None:
        sys.exit("Une autre purge est en cours.")
    print(("PLAN (rien n'est supprimé)" if plan else "PURGE APPLIQUÉE") +
          f" — erreurs {report.errors}" + (", reste à purger" if report.capped else ""))
    for table, n in report.deleted.items():
        print(f"  {table:26} {n}")

def _fmt(ts) -> str:
    return ts.strftime("%Y-%m-%d %H:%M:%S UTC") if ts else "-"


def _print_candidates(cands) -> None:
    if not cands:
        print("  (personne)")
    for c in cands:
        print(f"  {c.entry.login_name[:40]:40} {c.member or '-':30} dossier {c.record_status} depuis {_fmt(c.since)}")


def _confirm(expected: str, given: str | None) -> bool:
    if given is not None:
        return given == expected
    if not sys.stdin.isatty():
        return False
    return input(f"Saisir {expected} pour confirmer : ").strip() == expected


def blocking_mode(node_name: str, mode: str, confirmation: str | None) -> None:
    from app.core.config import get_settings
    from app.domain.clock import SystemClock
    from app.services import blocklist as bl

    settings = get_settings()
    with get_sessionmaker()() as db:
        try:
            node = bl.node_by_name(db, node_name)
            if mode == bl.ENFORCE:
                if not settings.enforcer_enabled:
                    raise bl.BlocklistError("ENFORCER_ENABLED=false : aucun noeud ne peut passer en enforce")
                cands = bl.candidates(db, SystemClock(), node.id)
                print(f"{node.name} passera en BLOCAGE RÉEL. Seraient bloqués maintenant ({len(cands)}) :")
                _print_candidates(cands)
                if len(cands) > settings.blocklist_max_new:
                    print(f"Plus de {settings.blocklist_max_new} : la liste sera retenue jusqu'à "
                          f"« blocklist release --node {node.name} ».")
                if node.blocking_mode != bl.ENFORCE and not _confirm("ACTIVER", confirmation):
                    sys.exit("Annulé : rien n'a changé.")
            old, new = bl.set_mode(db, node, mode, enforcer_enabled=settings.enforcer_enabled)
            db.commit()
        except bl.BlocklistError as exc:
            sys.exit(f"Refusé : {exc}.")
    if old == new:
        print(f"{node_name} : déjà en {new}, rien n'a changé.")
    else:
        print(f"{node_name} : {old} → {new}. L'agent l'applique à sa prochaine requête (≤ 1 min).")


def blocklist_cmd(action: str, node_name: str, confirmation: str | None) -> None:
    from app.core.config import get_settings
    from app.domain.clock import SystemClock
    from app.services import blocklist as bl

    settings = get_settings()
    with get_sessionmaker()() as db:
        try:
            node = bl.node_by_name(db, node_name)
            if action == "release":
                if node.blocklist_hold_since is None:
                    raise bl.BlocklistError("aucune liste retenue pour ce noeud")
                cands = bl.candidates(db, SystemClock(), node.id)
                print(f"{node.name} : la liste complète sera appliquée ({len(cands)}) :")
                _print_candidates(cands)
                if not _confirm("LIBERER", confirmation):
                    sys.exit("Annulé : rien n'a changé.")
                bl.release(db, SystemClock(), node, enforcer_enabled=settings.enforcer_enabled)
                db.commit()
                print("Libérée. L'agent l'applique à sa prochaine requête (≤ 1 min).")
                return
            info = bl.summary(db, node, settings.enforcer_enabled)
            cands = bl.candidates(db, SystemClock(), node.id)
            rows = bl.history(db, node)
        except bl.BlocklistError as exc:
            sys.exit(f"Refusé : {exc}.")
    print(f"Exit Node {info['name']} : blocking_mode={info['blocking_mode']}, mode effectif={info['effective_mode']} "
          f"(ENFORCER_ENABLED={'true' if settings.enforcer_enabled else 'false'})")
    print(f"Liste servie : {info['served_count']} login(s), version {(info['served_version'] or '-')[:12]}")
    print(f"Appliquée par l'agent : {info['applied_count'] if info['applied_count'] is not None else '-'} login(s), "
          f"mode {info['applied_mode'] or '-'}, version {(info['applied_version'] or '-')[:12]}, "
          f"rapport {_fmt(info['reported_at'])}" + (f", ERREUR {info['error']}" if info['error'] else ""))
    if info["hold_since"]:
        print(f"RETENUE depuis {_fmt(info['hold_since'])} : plus de {settings.blocklist_max_new} nouveaux blocages "
              f"→ vérifier puis « blocklist release --node {info['name']} »")
    print(f"À bloquer maintenant ({len(cands)}) :")
    _print_candidates(cands)
    print("Historique (10 dernières versions) :")
    for r in rows:
        print(f"  {_fmt(r.created_at)} {r.status:8} {r.mode:8} {len(r.entries):3} login(s) +{r.added} -{r.removed} "
              f"{r.version[:12]} par {r.created_by}")


def main() -> None:
    parser = argparse.ArgumentParser(prog="app.cli")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p1 = sub.add_parser("create-admin")
    p1.add_argument("--email", required=True)
    p1.add_argument("--name")
    p2 = sub.add_parser("set-password")
    p2.add_argument("--email", required=True)
    p3 = sub.add_parser("create-agent")
    p3.add_argument("--name", required=True)
    p3.add_argument("--ip", required=True)
    p3.add_argument("--rotate", action="store_true")
    p4 = sub.add_parser("revoke-agent")
    p4.add_argument("--key-id", required=True)
    p5 = sub.add_parser("protect-identity")
    p5.add_argument("--login", required=True)
    p5.add_argument("--reason")
    sub.add_parser("show-identities")
    p7 = sub.add_parser("reconcile")
    p7.add_argument("--plan", action="store_true", help="calcule sans rien écrire")
    p8 = sub.add_parser("purge")
    p8.add_argument("--plan", action="store_true", help="compte sans rien supprimer")
    p9 = sub.add_parser("blocking-mode", help="mode de blocage d'un Exit Node (simulate ou enforce)")
    p9.add_argument("--node", required=True)
    p9.add_argument("--mode", required=True, choices=["simulate", "enforce"])
    p9.add_argument("--confirmation", help="ACTIVER, pour passer en enforce sans question")
    p10 = sub.add_parser("blocklist", help="liste de blocage d'un Exit Node")
    p10.add_argument("action", choices=["show", "release"])
    p10.add_argument("--node", required=True)
    p10.add_argument("--confirmation", help="LIBERER, pour libérer sans question")
    args = parser.parse_args()
    if args.cmd == "create-admin":
        create_admin(args.email, args.name)
    elif args.cmd == "set-password":
        set_password(args.email)
    elif args.cmd == "create-agent":
        create_agent(args.name, args.ip, args.rotate)
    elif args.cmd == "revoke-agent":
        revoke_agent(args.key_id)
    elif args.cmd == "protect-identity":
        protect_identity(args.login, args.reason)
    elif args.cmd == "show-identities":
        show_identities()
    elif args.cmd == "purge":
        purge_once(args.plan)
    elif args.cmd == "blocking-mode":
        blocking_mode(args.node, args.mode, args.confirmation)
    elif args.cmd == "blocklist":
        blocklist_cmd(args.action, args.node, args.confirmation)
    else:
        reconcile_once(args.plan)


if __name__ == "__main__":
    main()
