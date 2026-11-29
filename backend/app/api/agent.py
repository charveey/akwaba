import json
import logging

from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ValidationError
from sqlalchemy.orm import Session

from app.api.agent_deps import require_agent
from app.api.deps import get_clock
from app.db.session import get_db
from app.domain.clock import Clock
from app.models.infra import ExitNode
from app.core.config import get_settings
from app.schemas.agent import BatchIn
from app.schemas.agent_blocklist import BlocklistRequest
from app.schemas.agent_heartbeat import HeartbeatIn
from app.services import blocklist as blocklist_svc
from app.services.agent_auth import AgentContext
from app.services.heartbeat import record_heartbeat
from app.services.ingest import BatchConflict, IngestRejected, ingest_batch

logger = logging.getLogger("akwaba.agent")
router = APIRouter(prefix="/agent", tags=["agent"])


def _validate(model: type, body: bytes) -> BaseModel:
    try:
        data = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(422, "JSON invalide")
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        # Emplacement et type seulement : jamais la valeur reçue (elle peut contenir un login).
        problems = [".".join(str(p) for p in e["loc"]) + " : " + e["type"] for e in exc.errors()[:5]]
        logger.warning("%s invalide %s", model.__name__, problems)
        raise HTTPException(422, {"message": "Requête invalide", "problems": problems})


@router.post("/ping")
async def ping(ctx: AgentContext = Depends(require_agent)) -> dict:
    """Valide toute la chaîne d'authentification. server_time permet à l'agent de mesurer son écart d'horloge."""
    return {"status": "ok", "exit_node": ctx.exit_node_name, "server_time": int(ctx.now)}


@router.post("/batches")
async def post_batch(
    ctx: AgentContext = Depends(require_agent),
    db: Session = Depends(get_db),
    clock: Clock = Depends(get_clock),
) -> dict:
    batch = _validate(BatchIn, ctx.body)
    try:
        result = await run_in_threadpool(ingest_batch, db, ctx, clock, batch)
    except IngestRejected as exc:
        logger.warning("lot refusé : %s", exc)
        raise HTTPException(422, str(exc))
    except BatchConflict:
        logger.warning("lot refusé : batch_id déjà utilisé par un autre exit node")
        raise HTTPException(409, "Lot déjà reçu d'un autre agent")
    return {"status": result.status, "batch_id": str(batch.batch_id), "observations": result.observations}


@router.post("/heartbeat")
async def post_heartbeat(
    ctx: AgentContext = Depends(require_agent),
    db: Session = Depends(get_db),
) -> dict:
    hb = _validate(HeartbeatIn, ctx.body)
    await run_in_threadpool(record_heartbeat, db, ctx, hb)
    return {"status": "ok", "server_time": int(ctx.now)}


def _blocklist(db: Session, clock: Clock, ctx: AgentContext, req: BlocklistRequest) -> dict:
    settings = get_settings()
    node = db.get(ExitNode, ctx.exit_node_id, with_for_update=True)   # un seul calcul à la fois par noeud
    actor = f"agent:{ctx.exit_node_name}"
    now = clock.now()
    blocklist_svc.record_report(db, node, blocklist_svc.AgentReport(
        req.applied_version, req.applied_mode, req.applied_count, req.error), now, actor)
    served = blocklist_svc.serve(db, clock, node, enforcer_enabled=settings.enforcer_enabled,
                                 max_new=settings.blocklist_max_new, actor=actor)
    db.commit()
    return served.as_response(now)


@router.post("/blocklist")
async def post_blocklist(
    ctx: AgentContext = Depends(require_agent),
    db: Session = Depends(get_db),
    clock: Clock = Depends(get_clock),
) -> dict:
    """V2b : l'agent rapporte ce qu'il a appliqué et reçoit la liste à appliquer (mode simulate ou enforce)."""
    req = _validate(BlocklistRequest, ctx.body)
    return await run_in_threadpool(_blocklist, db, clock, ctx, req)
