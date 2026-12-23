import uuid
from typing import Optional, List, Dict, Any
from datetime import datetime
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from common.database import get_db
from common.rbac import require_admin, require_curator_or_admin
from models import (
    DSpaceItem, EnrichmentProposal, Status, ProposalStatus, FieldProposal, ItemCategory,
    Job, DSpaceSyncLog
)
from services.orchestrator_service import MS4Orchestrator

router = APIRouter(
    prefix="/v3/proposals",
    tags=["V3 Proposals & Curation"],
    dependencies=[Depends(require_curator_or_admin)],
)

orchestrator = MS4Orchestrator()


class DetectItemRequest(BaseModel):
    uuid_dspace: str = Field(description="UUID del ítem en DSpace-CRIS")
    doi: Optional[str] = Field(default=None, description="DOI de la publicación")
    title: Optional[str] = Field(default=None, description="Título de la publicación")
    last_modified_dspace: Optional[datetime] = Field(default=None, description="Fecha de modificación en DSpace")
    force_reprocess: bool = Field(default=False, description="Forzar reproceso si estaba rechazada")


class DetectMissingItemPayload(BaseModel):
    item_id: Optional[str] = None
    uuid_dspace: Optional[str] = None
    title: Optional[str] = Field(default=None, max_length=1000)
    doi: Optional[str] = Field(default=None, max_length=512)
    missing_fields: Optional[List[str]] = None
    last_modified_dspace: Optional[datetime] = None

    model_config = {"extra": "ignore"}


class DetectMissingBatchRequest(BaseModel):
    items: List[DetectMissingItemPayload] = Field(default_factory=list, max_length=100)

    model_config = {"extra": "ignore"}


class CurationDecisionRequest(BaseModel):
    user_id: Optional[uuid.UUID] = None  # legacy; never used for authorization
    decision: str = Field(description="'Aprobar', 'Rechazar' o 'Editar'")
    edited_fields: Optional[Dict[str, str]] = Field(default=None, description="Diccionario {campo: nuevo_valor}")
    rejection_reason: Optional[str] = Field(default=None, description="Motivo en caso de rechazo")
    dspace_live_last_modified: Optional[datetime] = Field(default=None, description="Timestamp actual de DSpace para verificar concurrencia")


@router.post("/detect")
def detect_item(payload: DetectItemRequest, db: Session = Depends(get_db)):
    """
    Detecta un ítem con campos faltantes en DSpace-CRIS.
    Aplica Idempotencia Temprana: omite si ya posee propuesta activa
    en estado En_revision, Aprobada, Exportada, Cargada o Cerrada.
    """
    item, msg = orchestrator.handle_detection(
        db=db,
        uuid_dspace=payload.uuid_dspace,
        doi=payload.doi,
        title=payload.title,
        last_modified_dspace=payload.last_modified_dspace,
        force_reprocess=payload.force_reprocess
    )
    if not item:
        return {"action": "SKIPPED", "message": msg}
    return {
        "action": "CREATED_OR_REOPENED",
        "message": msg,
        "item_id": str(item.id),
        "status": item.status.name if item.status else None
    }


@router.post("/detect-missing", dependencies=[Depends(require_admin)])
async def detect_missing_batch(payload: DetectMissingBatchRequest, db: Session = Depends(get_db)):
    """
    Recibe un lote de registros con metadatos faltantes detectados y ejecuta
    la detección e incorporación a la cola de enriquecimiento del agente IA.
    """
    results = []
    for it in payload.items:
        uid = it.uuid_dspace or it.item_id or ""
        item, msg = orchestrator.handle_detection(
            db=db,
            uuid_dspace=uid,
            doi=it.doi,
            title=it.title,
            last_modified_dspace=it.last_modified_dspace,
            force_reprocess=True
        )

        if item:
            try:
                await orchestrator.run_pipeline_for_item(db, item)
            except Exception as e_pipe:
                pass

        # Si el ítem corresponde a un ID numérico o UUID en dspace_enrichment_queue, ejecutar enriquecimiento
        try:
            from services.enrichment_service import EnrichmentService
            service = EnrichmentService()
            if uid.isdigit():
                await service.enrich_item_by_id(int(uid), db, classify_with_ai=True)
            elif uid:
                await service.enrich_item_by_uuid(uid, db, classify_with_ai=True)
        except Exception:
            pass

        results.append({
            "item_id": str(item.id) if item else uid,
            "status": item.status.name if item and item.status else "EN_PROCESO",
            "message": msg
        })

    return {
        "status": "success",
        "processed": len(results),
        "results": results
    }


@router.get("/")
def list_proposals(
    status_filter: Optional[str] = Query(None, description="Filtrar por nombre de estado formal"),
    page: int = Query(0, ge=0),
    size: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db)
):
    """Lista las propuestas de enriquecimiento con filtrado por estado y paginación."""
    query = db.query(EnrichmentProposal).join(DSpaceItem)
    if status_filter:
        query = query.join(Status).filter(Status.name == status_filter)

    total = query.count()
    items = query.order_by(EnrichmentProposal.created_at.desc()).offset(page * size).limit(size).all()

    return {
        "total": total,
        "page": page,
        "size": size,
        "items": [
            {
                "id": str(i.id),
                "uuid_dspace": i.dspace_item.uuid_dspace if i.dspace_item else None,
                "doi": i.dspace_item.doi if i.dspace_item else None,
                "title": i.dspace_item.title if i.dspace_item else None,
                "status": i.status.name if i.status else None,
                "oa_status": next((fp.final_value or fp.proposed_value for fp in i.field_proposals if fp.field_name == "dc.rights.accessRights"), None),
                "created_at": i.created_at.isoformat() if i.created_at else None,
                "updated_at": i.updated_at.isoformat() if i.updated_at else None
            }
            for i in items
        ]
    }


@router.get("/{item_id}")
def get_proposal_detail(item_id: uuid.UUID, db: Session = Depends(get_db)):
    """Obtiene el detalle atómico completo de una propuesta, su proveniencia y asignaciones."""
    item = db.query(EnrichmentProposal).filter(EnrichmentProposal.id == item_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Propuesta no encontrada")

    f_map = {fp.field_name: (fp.final_value if fp.final_value is not None else fp.proposed_value) for fp in item.field_proposals}
    dspace_item = item.dspace_item
    funding = item.fundings[0] if item.fundings else None

    proposals = [
        {
            "id": str(p.id),
            "field_name": p.field_name,
            "original_dspace_value": p.original_dspace_value,
            "proposed_value": p.proposed_value,
            "source": p.source,
            "rule_applied": p.rule_applied,
            "final_value": p.final_value,
            "field_status": p.field_status,
            "is_edited_by_curator": p.is_edited_by_curator,
            "retrieved_at": p.retrieved_at.isoformat() if p.retrieved_at else None
        }
        for p in item.field_proposals
    ]

    categories = [
        {
            "id_category": str(c.id_category),
            "origin": c.origin,
            "priority_order": c.priority_order,
            "confidence_score": c.confidence_score
        }
        for c in item.categories
    ]

    sync_logs = [
        {
            "id": str(s.id),
            "sync_type": s.sync_type,
            "http_status_code": s.http_status_code,
            "synced_at": s.synced_at.isoformat() if s.synced_at else None
        }
        for s in item.sync_logs
    ]

    return {
        "id": str(item.id),
        "uuid_dspace": dspace_item.uuid_dspace if dspace_item else None,
        "doi": dspace_item.doi if dspace_item else None,
        "title": dspace_item.title if dspace_item else None,
        "abstract": f_map.get("dc.description.abstract"),
        "author_keywords": f_map.get("dc.subject"),
        "automated_concepts": f_map.get("cris.concept"),
        "oa_status": f_map.get("dc.rights.accessRights"),
        "license": f_map.get("dc.rights.uri"),
        "version_type": f_map.get("oaire.version"),
        "funding_agency": funding.funding_agency if funding else f_map.get("dc.description.sponsorship"),
        "funding_id": funding.funding_id if funding else None,
        "funding_grant_number": funding.funding_grant_number if funding else None,
        "status": item.status.name if item.status else None,
        "last_modified_dspace": dspace_item.last_modified_dspace.isoformat() if dspace_item and dspace_item.last_modified_dspace else None,
        "proposals": proposals,
        "categories": categories,
        "sync_logs": sync_logs
    }


@router.post("/{item_id}/dispatch-async")
def dispatch_async(item_id: uuid.UUID, db: Session = Depends(get_db)):
    """Despacha la solicitud de recuperación a RabbitMQ para procesamiento asíncrono en MS1."""
    item = db.query(EnrichmentProposal).filter(EnrichmentProposal.id == item_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Propuesta no encontrada")

    published = orchestrator.dispatch_retrieval_async(db, item)
    return {
        "status": "DISPATCHED_ASYNC" if published else "FAILED_DISPATCH",
        "queue": "dspace.retrieval.requests",
        "item_id": str(item.id)
    }


@router.post("/{item_id}/curate")
async def curate_proposal(
    item_id: uuid.UUID,
    payload: CurationDecisionRequest,
    db: Session = Depends(get_db),
    claims: dict = Depends(require_curator_or_admin),
):
    """Aplica la decisión del curador humano con revalidación de concurrencia y bitácora inmutable."""
    item = db.query(EnrichmentProposal).filter(EnrichmentProposal.id == item_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Propuesta no encontrada")

    res = await orchestrator.apply_curation(
        db=db,
        item=item,
        user_id=uuid.UUID(claims["sub"]),
        decision=payload.decision,
        edited_fields=payload.edited_fields,
        rejection_reason=payload.rejection_reason,
        dspace_live_last_modified=payload.dspace_live_last_modified
    )
    return res


@router.post("/export-csv")
def export_approved_proposals(db: Session = Depends(get_db), claims: dict = Depends(require_curator_or_admin)):
    """
    Genera lotes CSV estructurados para DSpace con CERO celdas vacías
    según el protocolo de exportación segura en dos pasos.
    """
    batches = orchestrator.export_csv_zero_empty_cells(db, user_id=claims["sub"])
    return {
        "status": "success",
        "total_batches": len(batches),
        "batches": batches
    }


@router.post("/{item_id}/mark-loaded", dependencies=[Depends(require_admin)])
def mark_as_loaded(item_id: uuid.UUID, http_status_code: int = 200, db: Session = Depends(get_db)):
    """Transita una propuesta desde 'Exportada' a 'Cargada' tras importación en DSpace-CRIS."""
    res = orchestrator.mark_as_loaded(db, item_id, http_status_code=http_status_code)
    if "error" in res:
        raise HTTPException(status_code=404, detail=res["error"])
    return res


@router.post("/{item_id}/mark-closed", dependencies=[Depends(require_admin)])
def mark_as_closed(item_id: uuid.UUID, db: Session = Depends(get_db)):
    """Transita una propuesta desde 'Cargada' a 'Cerrada' completando el ciclo formal."""
    res = orchestrator.mark_as_closed(db, item_id)
    if "error" in res:
        raise HTTPException(status_code=404, detail=res["error"])
    return res
