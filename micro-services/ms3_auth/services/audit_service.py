import uuid
from datetime import datetime
from typing import Optional, Dict, Any, List
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from models import AuditLog, User, Role


class MS3AuditWorker:
    """
    Microservicio 3: Gestión inmutable de auditoría (INSERT-only).
    Escribe exclusivamente en Audit_Log, User y Role.
    """

    def record_action(
        self,
        db: Session,
        user_id: Optional[Any] = None,
        item_id: Optional[Any] = None,
        action: str = "Acción",
        previous_value: Optional[Dict[str, Any]] = None,
        new_value: Optional[Dict[str, Any]] = None,
        rejection_reason: Optional[str] = None,
        proposal_id: Optional[Any] = None,
        field_proposal_id: Optional[Any] = None,
        event_id: Optional[Any] = None,
        commit: bool = True,
    ) -> AuditLog:
        def _parse_uuid_early(val: Optional[Any]) -> Optional[uuid.UUID]:
            if val is None or str(val).strip() == "":
                return None
            try:
                return uuid.UUID(str(val).strip())
            except (ValueError, TypeError):
                return None

        resolved_event_uuid = uuid.UUID(str(event_id)) if event_id else None
        try:
            resolved_user_uuid = uuid.UUID(str(user_id))
        except (ValueError, TypeError):
            raise ValueError("Actor de auditoría obligatorio e inválido")
        if not db.query(User).filter(User.id == resolved_user_uuid).first():
            raise ValueError("Actor de auditoría no registrado")
        # Normalizar acción según ck_audit_log_action
        act_clean = str(action).strip()
        act_lower = act_clean.lower()
        if act_lower in ["login", "inicio_sesion", "inicio sesion", "inicio de sesion", "iniciar sesion"]:
            act_clean = "Inicio de sesión"
        elif act_lower in ["logout", "cierre_sesion", "cierre sesion", "cierre de sesion"]:
            act_clean = "Cierre de sesión"
        elif act_lower in ["monitoreo", "monitoreo de registros", "monitorear", "escanear", "scan", "monitoreo_registros"]:
            act_clean = "Monitoreo de registros"
        elif act_lower in ["abrir", "open"]:
            act_clean = "Abrir"
        elif act_lower in ["aprobar", "aprobado", "approved", "aprobacion"]:
            act_clean = "Aprobar"
        elif act_lower in ["rechazar", "rechazado", "rejected", "rechazo"]:
            act_clean = "Rechazar"
        elif act_lower in ["editar", "editado", "edit", "edicion"]:
            act_clean = "Editar"
        elif act_lower in ["validar", "validado", "validated", "validacion"]:
            act_clean = "Validar"
        elif act_lower in ["invalidar", "invalidado", "invalidate"]:
            act_clean = "Invalidar"
        elif act_lower in ["exportar", "export", "exportado"]:
            act_clean = "Exportar"
        elif act_lower in ["crear usuario", "create_user", "nuevo usuario"]:
            act_clean = "Crear Usuario"

        def _parse_uuid(val: Optional[Any]) -> Optional[uuid.UUID]:
            if val is None or str(val).strip() == "":
                return None
            try:
                return uuid.UUID(str(val).strip())
            except (ValueError, TypeError):
                return None

        resolved_proposal_uuid = _parse_uuid(proposal_id if proposal_id is not None else item_id)
        resolved_field_proposal_uuid = _parse_uuid(field_proposal_id)

        entry = AuditLog(
            id_user=resolved_user_uuid,
            id_proposal=resolved_proposal_uuid,
            id_field_proposal=resolved_field_proposal_uuid,
            event_id=resolved_event_uuid,
            action=act_clean,
            previous_value=previous_value,
            new_value=new_value,
            rejection_reason=rejection_reason,
            timestamp=datetime.utcnow()
        )
        def same_event(existing):
            fields = ("id_user", "id_proposal", "id_field_proposal", "action", "previous_value", "new_value", "rejection_reason")
            if any(getattr(existing, f) != getattr(entry, f) for f in fields):
                raise ValueError("Identificador de evento reutilizado con contenido divergente")
            return existing

        if resolved_event_uuid:
            existing = db.query(AuditLog).filter(AuditLog.event_id == resolved_event_uuid).first()
            if existing:
                return same_event(existing)
            try:
                with db.begin_nested():
                    db.add(entry)
                    db.flush()
            except IntegrityError:
                existing = db.query(AuditLog).filter(AuditLog.event_id == resolved_event_uuid).first()
                if existing is None:
                    raise
                return same_event(existing)
        else:
            db.add(entry)
            db.flush()
        if commit:
            db.commit()
            db.refresh(entry)
        return entry

    def get_logs_for_item(self, db: Session, item_id: Any) -> List[AuditLog]:
        try:
            proposal_uuid = uuid.UUID(str(item_id).strip())
        except (ValueError, TypeError):
            return []
        return db.query(AuditLog).filter(
            AuditLog.id_proposal == proposal_uuid
        ).order_by(AuditLog.timestamp.desc()).all()

    def verify_permission(self, db: Session, user_id: uuid.UUID, required_role: str) -> bool:
        user = db.query(User).filter(User.id == user_id, User.is_active == True).first()
        if not user or not user.role or user.approval_status != "APPROVED":
            return False
        return user.role.name == required_role

