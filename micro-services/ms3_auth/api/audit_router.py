import uuid
from fastapi import APIRouter, Depends, HTTPException, status, Query
from sqlalchemy.orm import Session
from common.database import get_db
from common.service_auth import require_ms4_audit_writer
from security import require_admin
from models import AuditLogCreateRequest, AuditLogDTO
from services.audit_service import MS3AuditWorker

router = APIRouter(prefix="/audit", tags=["Audit Log"])
audit_worker = MS3AuditWorker()

@router.post("/", status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_ms4_audit_writer)])
def record_audit(payload: AuditLogCreateRequest, db: Session = Depends(get_db)):
    """
    Registra una decisión de curaduría humana de manera inmutable (INSERT-only).
    """
    if not payload.event_id or not payload.user_id:
        raise HTTPException(422, "Evento y actor obligatorios")
    try:
        entry = audit_worker.record_action(
            db=db,
            user_id=payload.user_id,
            proposal_id=payload.proposal_id or payload.item_id,
            field_proposal_id=payload.field_proposal_id,
            event_id=payload.event_id,
            action=payload.action,
            previous_value=payload.previous_value,
            new_value=payload.new_value,
            rejection_reason=payload.rejection_reason
        )
        return {
            "id": str(entry.id),
            "status": "recorded",
            "timestamp": entry.timestamp.isoformat()
        }
    except ValueError:
        raise HTTPException(status_code=422, detail="Evento de auditoría inválido")
    except Exception:
        db.rollback()
        raise HTTPException(status_code=503, detail="No se pudo persistir la auditoría")

@router.get("/", dependencies=[Depends(require_admin)])
def list_all_audit_logs(
    limit: int = Query(1000, ge=1, le=1000),
    db: Session = Depends(get_db)
):
    """Retorna los registros globales de auditoría inmutable (INSERT-only)."""
    from sqlalchemy.orm import joinedload
    from models import AuditLog, User
    entries = (
        db.query(AuditLog)
        .options(joinedload(AuditLog.user).joinedload(User.role))
        .order_by(AuditLog.timestamp.desc())
        .limit(limit)
        .all()
    )
    return [
        {
            "id": str(e.id),
            "user_id": str(e.id_user) if e.id_user else "",
            "user_name": f"{e.user.name} {e.user.last_name}".strip() if e.user else "Usuario Institucional",
            "user_email": e.user.email if e.user else "",
            "role": e.user.role.name if (e.user and e.user.role) else "Curador",
            "proposal_id": str(e.id_proposal) if e.id_proposal else "",
            "field_proposal_id": str(e.id_field_proposal) if e.id_field_proposal else "",
            "item_id": str(e.id_proposal) if e.id_proposal else "",
            "action": e.action,
            "previous_value": e.previous_value,
            "new_value": e.new_value,
            "rejection_reason": e.rejection_reason,
            "timestamp": e.timestamp.isoformat() if e.timestamp else ""
        }
        for e in entries
    ]

@router.get("/{item_id}", dependencies=[Depends(require_admin)])
def get_audit_trail(item_id: str, db: Session = Depends(get_db)):
    """Recupera la trazabilidad inmutable de un ítem para auditoría institucional."""
    entries = audit_worker.get_logs_for_item(db, item_id)
    return [
        {
            "id": str(e.id),
            "user_id": str(e.id_user) if e.id_user else "",
            "action": e.action,
            "previous_value": e.previous_value,
            "new_value": e.new_value,
            "rejection_reason": e.rejection_reason,
            "timestamp": e.timestamp.isoformat() if e.timestamp else ""
        }
        for e in entries
    ]

