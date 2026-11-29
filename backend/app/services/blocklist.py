"""V2b : liste de blocage de chaque Exit Node, calculée à la demande de son agent.

Le backend n'exécute aucune action réseau : il sert une liste de logins ; l'agent du noeud l'applique (V2c).

Un login est dans la liste d'un noeud si, à cet instant :
  - son identité a été vue sur CE noeud ;
  - elle a un dossier de quarantaine ouvert dans un statut bloquant (EXPIRED, PENDING_REVOCATION) ;
  - la dernière décision du réconciliateur pour elle est WOULD_BLOCK ;
  - son verdict EN DIRECT est dans BLOCKABLE_VERDICTS (V2 : membre dont l'abonnement est expiré seulement) ;
    un paiement enregistré la retire donc dès la requête suivante de l'agent, sans attendre le réconciliateur ;
  - elle n'est pas protégée (le verdict serait alors PROTECTED).

Mode effectif d'un noeud : 'enforce' seulement si ENFORCER_ENABLED=true ET blocking_mode='enforce', sinon
'simulate' (l'agent journalise ce qu'il bloquerait, sans rien bloquer).

Plafond (mode enforce seulement) : si la liste ajouterait plus de BLOCKLIST_MAX_NEW logins par rapport à la
dernière liste servie dans ce mode, les AJOUTS sont retenus (les retraits, eux, passent toujours) jusqu'à
libération par un administrateur (blocklist release). Chaque liste servie, retenue ou libérée est historisée
dans blocklist_versions (append-only).
"""
import hashlib
import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Optional, Sequence, Tuple

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain import quarantine as q
from app.domain.clock import Clock
from app.domain.identity import Verdict
from app.models.audit import AuditLog
from app.models.infra import BlocklistVersion, ExitNode, ExitNodeIdentity, QuarantineRecord
from app.services import quarantine as quarantine_svc
from app.services.identities import evaluate_identities

SIMULATE, ENFORCE = "simulate", "enforce"
MODES = (SIMULATE, ENFORCE)
# V2 : seuls les membres identifiés dont l'abonnement est expiré sont bloqués. Les identités inconnues
# (UNKNOWN_IDENTITY) restent en simulation (décision de l'administrateur, V2b).
BLOCKABLE_VERDICTS = frozenset({Verdict.EXPIRED_CANDIDATE})


class BlocklistError(Exception):
    """Refus d'une commande d'administration (message destiné à l'administrateur)."""


@dataclass(frozen=True, order=True)
class Entry:
    login_name: str
    tailscale_user_id: Optional[int]

    def as_dict(self) -> dict:
        return {"login_name": self.login_name, "tailscale_user_id": self.tailscale_user_id}


@dataclass
class Candidate:
    """Pour l'affichage d'administration : pourquoi un login est (ou non) dans la liste."""
    entry: Entry
    member: Optional[str]
    record_status: str
    since: datetime


@dataclass
class Served:
    mode: str
    version: str
    entries: List[Entry]
    held: bool = False
    withheld: List[Entry] = field(default_factory=list)

    def as_response(self, now: datetime) -> dict:
        return {"mode": self.mode, "version": self.version, "entries": [e.as_dict() for e in self.entries],
                "held": self.held, "generated_at": int(now.timestamp())}


# ------------------------------------------------------------------ calculs

def effective_mode(enforcer_enabled: bool, node: ExitNode) -> str:
    return ENFORCE if enforcer_enabled and node.blocking_mode == ENFORCE else SIMULATE


def version_of(mode: str, entries: Sequence[Entry]) -> str:
    canonical = json.dumps({"mode": mode, "entries": [[e.login_name, e.tailscale_user_id] for e in sorted(entries)]},
                           separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def candidates(db: Session, clock: Clock, node_id: uuid.UUID) -> List[Candidate]:
    """Logins à bloquer sur ce noeud maintenant, triés. Lecture seule."""
    blocked = {r.exit_node_identity_id: r for r in db.execute(
        select(QuarantineRecord)
        .join(ExitNodeIdentity, ExitNodeIdentity.id == QuarantineRecord.exit_node_identity_id)
        .where(ExitNodeIdentity.exit_node_id == node_id, QuarantineRecord.status.in_(q.BLOCKED_STATUSES))
    ).scalars()}
    if not blocked:
        return []
    last = quarantine_svc._last_decisions(db)
    user_ids = dict(db.execute(
        select(ExitNodeIdentity.id, ExitNodeIdentity.tailscale_user_id).where(ExitNodeIdentity.id.in_(blocked))
    ).all())
    page = evaluate_identities(db, clock, verdict=None, active_now=None, q=None, limit=100_000, offset=0)
    out = []
    for item in page.items:
        record = blocked.get(item.id)
        if record is None or last.get(item.id) != q.WOULD_BLOCK:
            continue
        if quarantine_svc._status_verdict(item) not in BLOCKABLE_VERDICTS:
            continue
        out.append(Candidate(Entry(item.login_name, user_ids.get(item.id)),
                             item.member.full_name if item.member else None, record.status, record.started_at))
    return sorted(out, key=lambda c: c.entry)


def _rows(db: Session, node_id) -> List[BlocklistVersion]:
    return list(db.execute(select(BlocklistVersion).where(BlocklistVersion.exit_node_id == node_id)
                           .order_by(BlocklistVersion.id)).scalars())


def _entries(row: BlocklistVersion) -> List[Entry]:
    return sorted(Entry(e["login_name"], e.get("tailscale_user_id")) for e in row.entries)


def _base(rows: List[BlocklistVersion], mode: str) -> Optional[BlocklistVersion]:
    """Dernière liste servie ou libérée DANS CE MODE : passer en enforce repart d'une liste vide, donc le
    plafond s'applique aussi à la bascule."""
    for row in reversed(rows):
        if row.mode == mode and row.status in ("served", "released"):
            return row
    return None


def _audit(db: Session, action: str, node: ExitNode, actor: str, details: dict) -> None:
    db.add(AuditLog(actor_label=actor, action=action, entity_type="exit_node", entity_id=str(node.id),
                    details={"exit_node": node.name, **details}))


def _insert(db: Session, node: ExitNode, mode: str, status: str, entries: List[Entry], base: List[Entry],
            created_by: str) -> BlocklistVersion:
    row = BlocklistVersion(exit_node_id=node.id, version=version_of(mode, entries), mode=mode, status=status,
                           entries=[e.as_dict() for e in entries], created_by=created_by,
                           added=len(set(entries) - set(base)), removed=len(set(base) - set(entries)))
    db.add(row)
    return row


# ------------------------------------------------------------------ service à l'agent

def serve(db: Session, clock: Clock, node: ExitNode, *, enforcer_enabled: bool, max_new: int,
          actor: str = "agent") -> Served:
    """Liste à appliquer par l'agent de ce noeud. Historise toute nouvelle version. L'appelant fait le commit."""
    now = clock.now()
    mode = effective_mode(enforcer_enabled, node)
    desired = [c.entry for c in candidates(db, clock, node.id)]
    rows = _rows(db, node.id)
    base_row = _base(rows, mode)
    base = _entries(base_row) if base_row else []
    added = sorted(set(desired) - set(base))

    held = mode == ENFORCE and len(added) > max_new
    served = sorted(set(base) & set(desired)) if held else desired
    withheld = added if held else []

    version = version_of(mode, served)
    if base_row is None or base_row.version != version:
        row = _insert(db, node, mode, "served", served, base, actor)
        db.flush()
        rows.append(row)
        _audit(db, "blocklist.changed", node, actor, {
            "mode": mode, "version": version, "count": len(served), "added": row.added, "removed": row.removed,
            "added_logins": sorted(e.login_name for e in set(served) - set(base)),
            "removed_logins": sorted(e.login_name for e in set(base) - set(served)),
        })

    if held:
        # Une seule ligne « held » par liste retenue : rien n'est réécrit tant qu'elle ne change pas.
        held_version = version_of(mode, desired)
        last_held = next((r for r in reversed(rows) if r.status == "held"), None)
        last_release = next((r for r in reversed(rows) if r.status == "released"), None)
        fresh = last_held is not None and last_held.version == held_version and (
            last_release is None or last_held.id > last_release.id)
        if not fresh:
            _insert(db, node, mode, "held", desired, base, actor)
            _audit(db, "blocklist.held", node, actor,
                   {"mode": mode, "withheld": len(withheld), "max_new": max_new,
                    "logins": [e.login_name for e in withheld]})
        if node.blocklist_hold_since is None:
            node.blocklist_hold_since = now
    elif node.blocklist_hold_since is not None:
        node.blocklist_hold_since = None
    return Served(mode, version, served, held, withheld)


@dataclass
class AgentReport:
    applied_version: Optional[str]
    applied_mode: Optional[str]
    applied_count: Optional[int]
    error: Optional[str]


def record_report(db: Session, node: ExitNode, report: AgentReport, now: datetime, actor: str = "agent") -> None:
    """État rapporté par l'agent. Un changement de version appliquée ou d'erreur est audité."""
    if report.applied_version != node.blocklist_applied_version or report.applied_mode != node.blocklist_applied_mode:
        _audit(db, "blocklist.applied", node, actor, {"version": report.applied_version, "mode": report.applied_mode,
                                                      "count": report.applied_count})
    if report.error != node.blocklist_error:
        _audit(db, "blocklist.error" if report.error else "blocklist.error_cleared", node, actor,
               {"error": report.error})
    node.blocklist_applied_version = report.applied_version
    node.blocklist_applied_mode = report.applied_mode
    node.blocklist_applied_count = report.applied_count
    node.blocklist_error = report.error
    node.blocklist_reported_at = now


# ------------------------------------------------------------------ administration (CLI)

def node_by_name(db: Session, name: str) -> ExitNode:
    node = db.execute(select(ExitNode).where(ExitNode.name == name.strip())).scalar_one_or_none()
    if node is None:
        raise BlocklistError(f"Exit Node inconnu : {name}")
    return node


def set_mode(db: Session, node: ExitNode, mode: str, *, enforcer_enabled: bool, actor: str = "cli") -> Tuple[str, str]:
    """Change le blocking_mode. Refuse 'enforce' si l'interrupteur général est éteint. L'appelant fait le commit."""
    if mode not in MODES:
        raise BlocklistError(f"mode invalide : {mode} (simulate ou enforce)")
    if mode == ENFORCE and not enforcer_enabled:
        raise BlocklistError("ENFORCER_ENABLED=false : aucun noeud ne peut passer en enforce")
    old = node.blocking_mode
    if old != mode:
        node.blocking_mode = mode
        _audit(db, "exit_node.blocking_mode_changed", node, actor, {"from": old, "to": mode})
    return old, mode


def release(db: Session, clock: Clock, node: ExitNode, *, enforcer_enabled: bool, actor: str = "cli") -> List[Entry]:
    """Libère les ajouts retenus par le plafond : la liste complète actuelle devient la base. Commit par l'appelant."""
    if node.blocklist_hold_since is None:
        raise BlocklistError("aucune liste retenue pour ce noeud")
    mode = effective_mode(enforcer_enabled, node)
    desired = [c.entry for c in candidates(db, clock, node.id)]
    base_row = _base(_rows(db, node.id), mode)
    base = _entries(base_row) if base_row else []
    row = _insert(db, node, mode, "released", desired, base, actor)
    node.blocklist_hold_since = None
    _audit(db, "blocklist.released", node, actor, {"mode": mode, "version": row.version, "count": len(desired),
                                                   "added": row.added, "removed": row.removed})
    return desired


def history(db: Session, node: ExitNode, limit: int = 10) -> List[BlocklistVersion]:
    return _rows(db, node.id)[-limit:]


def summary(db: Session, node: ExitNode, enforcer_enabled: bool) -> Dict[str, object]:
    rows = _rows(db, node.id)
    mode = effective_mode(enforcer_enabled, node)
    base_row = _base(rows, mode)
    return {
        "name": node.name, "blocking_mode": node.blocking_mode, "effective_mode": mode,
        "served_version": base_row.version if base_row else None,
        "served_count": len(base_row.entries) if base_row else 0,
        "applied_version": node.blocklist_applied_version, "applied_mode": node.blocklist_applied_mode,
        "applied_count": node.blocklist_applied_count, "reported_at": node.blocklist_reported_at,
        "error": node.blocklist_error, "hold_since": node.blocklist_hold_since,
    }
