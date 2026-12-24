import json
import os
import uuid
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional
from sqlalchemy.orm import Session, object_session
from common.metadata_values import TARGET_FIELDS, normalize_field_value as _normalize_field_value

from models import (
    DSpaceItem, EnrichmentProposal, ProposalStatusHistory,
    Status, ProposalStatus, FieldProposal, ProposalFunding,
    ItemCategory, CategoryCatalog, Job, DSpaceSyncLog
)

METRICS_HISTORY_FILE = os.getenv("METRICS_HISTORY_FILE", os.path.join(os.environ["DSPACE_CACHE_DIR"], "metrics_history.json") if os.getenv("DSPACE_CACHE_DIR") else "/tmp/dspace_metrics_history.json")

V4_TO_UI_ESTADO = {
    ProposalStatus.DETECTADA: "PENDIENTE",
    ProposalStatus.EN_RECUPERACION: "EN_PROCESO",
    ProposalStatus.EN_CLASIFICACION: "EN_PROCESO",
    ProposalStatus.COINCIDENCIA_DUDOSA: "PENDIENTE_VALIDACION",
    ProposalStatus.EN_REVISION: "ENRIQUECIDO",
    ProposalStatus.APROBADA: "COMPLETO",
    ProposalStatus.EXPORTADA: "EXPORTADO",
    ProposalStatus.CERRADA: "SINCRONIZADO_DSPACE",
    ProposalStatus.RECHAZADA: "RECHAZADO",
    ProposalStatus.INVALIDADA: "INVALIDADO",
}

UI_TO_V4_ESTADOS = {
    "PENDIENTE": [ProposalStatus.DETECTADA],
    "EN_PROCESO": [ProposalStatus.EN_RECUPERACION, ProposalStatus.EN_CLASIFICACION],
    "PENDIENTE_VALIDACION": [ProposalStatus.COINCIDENCIA_DUDOSA],
    "VALIDACION": [ProposalStatus.COINCIDENCIA_DUDOSA],
    "COINCIDENCIA_DUDOSA": [ProposalStatus.COINCIDENCIA_DUDOSA],
    "ENRIQUECIDO": [ProposalStatus.EN_REVISION],
    "COMPLETO": [ProposalStatus.APROBADA],
    "APROBADO": [ProposalStatus.APROBADA],
    "SINCRONIZADO_DSPACE": [ProposalStatus.CERRADA],
    "EXPORTADO": [ProposalStatus.EXPORTADA],
    "RECHAZADO": [ProposalStatus.RECHAZADA],
    "INVALIDADO": [ProposalStatus.INVALIDADA],
    "ERROR": [ProposalStatus.EN_REVISION],
}


class InvalidStateTransitionError(ValueError):
    """Error lanzado cuando se intenta una transición de estado ilegal en EnrichmentProposal."""
    pass


ALLOWED_TRANSITIONS = {
    ProposalStatus.DETECTADA: {
        ProposalStatus.EN_RECUPERACION,
        ProposalStatus.COINCIDENCIA_DUDOSA,
        ProposalStatus.EN_CLASIFICACION,
        ProposalStatus.EN_REVISION,
        ProposalStatus.RECHAZADA,
        ProposalStatus.INVALIDADA,
    },
    ProposalStatus.EN_RECUPERACION: {
        ProposalStatus.DETECTADA,
        ProposalStatus.COINCIDENCIA_DUDOSA,
        ProposalStatus.EN_CLASIFICACION,
        ProposalStatus.EN_REVISION,
        ProposalStatus.RECHAZADA,
        ProposalStatus.INVALIDADA,
    },
    ProposalStatus.COINCIDENCIA_DUDOSA: {
        ProposalStatus.EN_RECUPERACION,
        ProposalStatus.EN_CLASIFICACION,
        ProposalStatus.EN_REVISION,
        ProposalStatus.RECHAZADA,
        ProposalStatus.INVALIDADA,
    },
    ProposalStatus.EN_CLASIFICACION: {
        ProposalStatus.DETECTADA,
        ProposalStatus.EN_RECUPERACION,
        ProposalStatus.EN_REVISION,
        ProposalStatus.COINCIDENCIA_DUDOSA,
        ProposalStatus.RECHAZADA,
        ProposalStatus.INVALIDADA,
    },
    ProposalStatus.EN_REVISION: {
        ProposalStatus.EN_RECUPERACION,
        ProposalStatus.APROBADA,
        ProposalStatus.RECHAZADA,
        ProposalStatus.INVALIDADA,
        ProposalStatus.DETECTADA,
    },
    ProposalStatus.APROBADA: {
        ProposalStatus.EXPORTADA,
        ProposalStatus.RECHAZADA,
        ProposalStatus.INVALIDADA,
    },
    ProposalStatus.EXPORTADA: {
        ProposalStatus.CERRADA,
        ProposalStatus.APROBADA,
        ProposalStatus.INVALIDADA,
    },
    ProposalStatus.INVALIDADA: set(),
    ProposalStatus.RECHAZADA: set(),
    ProposalStatus.CERRADA: set(),
}


# Los eventos de negocio son controlados por el servidor, nunca por el navegador.
EVENT_TARGETS = {
    "Inicio_recuperacion": {ProposalStatus.EN_RECUPERACION},
    "Despacho_RabbitMQ_MS1": {ProposalStatus.EN_RECUPERACION},
    "Inicio_enriquecimiento": {ProposalStatus.EN_RECUPERACION},
    "Inicio_clasificacion_MS2": {ProposalStatus.EN_CLASIFICACION},
    "MS1_consolidado": {ProposalStatus.EN_CLASIFICACION},
    "MS1_coincidencia_dudosa": {ProposalStatus.COINCIDENCIA_DUDOSA},
    "Match_dudoso": {ProposalStatus.COINCIDENCIA_DUDOSA},
    "MS1_DESCARTADA": {ProposalStatus.EN_REVISION},
    "MS1_SIN_DATOS": {ProposalStatus.EN_REVISION},
    "MS1_ERROR": {ProposalStatus.EN_REVISION},
    "MS1_error_max_reintentos": {ProposalStatus.EN_REVISION},
    "MS2_error_max_reintentos": {ProposalStatus.EN_REVISION},
    "Max_reintentos": {ProposalStatus.EN_REVISION},
    "MS2_clasificado": {ProposalStatus.EN_REVISION},
    "Enriquecido_para_revision": {ProposalStatus.EN_REVISION},
    "Sin_datos_revision_manual": {ProposalStatus.EN_REVISION},
    "Validacion_manual": {ProposalStatus.EN_REVISION, ProposalStatus.EN_CLASIFICACION},
    "Reencolado_por_error_servicio": {ProposalStatus.DETECTADA},
    "Error_enriquecimiento_reencolado": {ProposalStatus.DETECTADA},
    "Reencolado_manual": {ProposalStatus.DETECTADA},
    "Decision_aprobacion": {ProposalStatus.APROBADA},
    "Aprobacion_curador": {ProposalStatus.APROBADA},
    "Edicion_y_aprobacion": {ProposalStatus.APROBADA},
    "Decision_rechazo": {ProposalStatus.RECHAZADA},
    "Rechazo_curador": {ProposalStatus.RECHAZADA},
    "Exportacion_CSV": {ProposalStatus.EXPORTADA},
    "Exportacion_CSV_UI": {ProposalStatus.EXPORTADA},
    "Reconciliacion_timestamp_DSpace": {ProposalStatus.INVALIDADA},
    "Reconciliacion_todos_invalidados": {ProposalStatus.INVALIDADA},
    "Reconciliacion_carga_completa": {ProposalStatus.CERRADA},
    "Reconciliacion_carga_parcial": {ProposalStatus.APROBADA},
    "Expiracion_CSV_reapertura_Aprobada": {ProposalStatus.APROBADA},
    "Reemision_CSV": {ProposalStatus.APROBADA},
    "Verificacion_DSpace_exitosa": {ProposalStatus.CERRADA},
    "Clasificacion_muestra_VRIIC": {ProposalStatus.EN_REVISION},
    "Reset_clasificacion": {ProposalStatus.EN_REVISION, ProposalStatus.DETECTADA},
}


# An event is lawful only from the business stage that emits it.
_EVENT_ORIGINS = {
    "Inicio_recuperacion": {"Detectada", "En_recuperacion"},
    "Despacho_RabbitMQ_MS1": {"Detectada", "En_recuperacion"},
    "Inicio_enriquecimiento": {"Detectada", "En_recuperacion"},
    "Inicio_clasificacion_MS2": {"En_recuperacion", "En_clasificacion", "Coincidencia_dudosa"},
    "MS1_consolidado": {"En_recuperacion"},
    "MS1_coincidencia_dudosa": {"En_recuperacion"},
    "Match_dudoso": {"En_recuperacion"},
    "MS1_DESCARTADA": {"En_recuperacion"},
    "MS1_SIN_DATOS": {"En_recuperacion"},
    "MS1_ERROR": {"En_recuperacion"},
    "MS1_error_max_reintentos": {"En_recuperacion"},
    "MS2_error_max_reintentos": {"En_clasificacion"},
    "Max_reintentos": {"En_recuperacion", "En_clasificacion"},
    "MS2_clasificado": {"En_clasificacion"},
    "Enriquecido_para_revision": {"En_recuperacion", "En_clasificacion"},
    "Sin_datos_revision_manual": {"En_clasificacion"},
    "Validacion_manual": {"Coincidencia_dudosa"},
    "Reencolado_por_error_servicio": {"En_recuperacion", "En_clasificacion", "En_revision"},
    "Error_enriquecimiento_reencolado": {"En_recuperacion", "En_clasificacion", "En_revision"},
    "Reencolado_manual": {"En_revision", "Detectada"},
    "Decision_aprobacion": {"En_revision"},
    "Aprobacion_curador": {"En_revision"},
    "Edicion_y_aprobacion": {"En_revision"},
    "Decision_rechazo": {"Coincidencia_dudosa", "En_revision", "Aprobada"},
    "Rechazo_curador": {"Coincidencia_dudosa", "En_revision", "Aprobada"},
    "Exportacion_CSV": {"Aprobada"},
    "Exportacion_CSV_UI": {"Aprobada"},
    "Reconciliacion_carga_completa": {"Exportada"},
    "Reconciliacion_carga_parcial": {"Exportada"},
    "Expiracion_CSV_reapertura_Aprobada": {"Exportada"},
    "Reemision_CSV": {"Exportada"},
    "Verificacion_DSpace_exitosa": {"Exportada"},
    "Reconciliacion_timestamp_DSpace": set(ProposalStatus.ALL) - set(ProposalStatus.TERMINAL_STATES),
    "Reconciliacion_todos_invalidados": set(ProposalStatus.ALL) - set(ProposalStatus.TERMINAL_STATES),
}

def lock_proposal(db: Session, proposal: EnrichmentProposal) -> EnrichmentProposal:
    """Bloqueo de fila para serializar decisiones sobre la misma propuesta."""
    db.flush()
    locked = db.query(EnrichmentProposal).filter_by(id=proposal.id).populate_existing().with_for_update().one()
    db.expire(locked, ["status", "field_proposals", "fundings", "categories", "jobs"])
    return locked


def require_state(proposal: EnrichmentProposal, *allowed: str) -> None:
    actual = proposal.status.name if proposal.status else None
    if not proposal.is_active or actual not in allowed:
        raise InvalidStateTransitionError("La propuesta no está en un estado que permita esta operación.")



def get_or_create_status(db: Session, name: str) -> Status:
    st = db.query(Status).filter(Status.name == name).first()
    if not st:
        st = Status(
            name=name,
            is_terminal=name in ProposalStatus.TERMINAL_STATES,
            description=f"Estado {name}",
        )
        db.add(st)
        db.flush()
        db.refresh(st)
    return st


CSV_EXPIRATION_DAYS = int(os.getenv("CSV_EXPIRATION_DAYS", "7"))

OCDE_DSPACE_FIELD = os.getenv("DSPACE_OCDE_FIELD", "area_ocde")
ODS_DSPACE_FIELD = os.getenv("DSPACE_ODS_FIELD", "area_ods")
DSPACE_RECONCILABLE_FIELDS = {
    "dc.identifier.doi", "area_ocde", "area_ods",
    "dc.description.abstract",
    "dc.subject",
    "dc.description.sponsorship",
    "dc.rights.accessRights",
    "dc.rights.uri",
    "oaire.version",
    "cris.concept",
}



def parse_dspace_live_result(raw: Any) -> tuple[Optional[datetime], Optional[Dict[str, Optional[str]]]]:
    """
    Soporta retornos de dspace_live_checker como:
    - datetime (solo timestamp, compatibilidad)
    - tuple (last_modified, live_fields_dict)
    - dict {'last_modified': ..., 'fields': ...}
    """
    if raw is None:
        return None, None
    if isinstance(raw, datetime):
        return raw, None
    if isinstance(raw, tuple) and len(raw) == 2:
        return raw[0], raw[1]
    if isinstance(raw, dict):
        return raw.get("last_modified") or raw.get("last_modified_dspace"), raw["fields"] if "fields" in raw else raw.get("live_fields")
    return None, None


def reconcile_proposal_with_dspace(
    db: Session,
    proposal: EnrichmentProposal,
    live_last_modified: Optional[datetime],
    live_fields: Optional[Dict[str, Optional[str]]] = None,
    on_field_invalidated: Optional[Callable[[FieldProposal, Optional[str]], None]] = None,
) -> Dict[str, Any]:
    """
    Reconciliación campo por campo entre FieldProposal y DSpace-CRIS.
    Usa last_modified_dspace como optimización de lectura y, si cambió, evalúa cada campo:
    - Caso A (Exportada y live_val == final_value): fp.field_status = 'Cargado'
    - Caso B (live_val == original_dspace_value): conserva su estado (cambio externo ajeno)
    - Caso C (live_val != original_dspace_value y != final_value): solo ese campo -> 'Invalidado'
    """
    dspace_item = proposal.dspace_item
    stored_mod = dspace_item.last_modified_dspace if dspace_item else None

    if live_fields is None:
        if live_last_modified and stored_mod and live_last_modified != stored_mod:
            for fp in proposal.field_proposals:
                if fp.field_name in DSPACE_RECONCILABLE_FIELDS and fp.field_status not in ("Rechazado", "Cargado"):
                    fp.field_status = "Invalidado"
            transition_proposal(db, proposal, ProposalStatus.INVALIDADA, "Reconciliacion_timestamp_DSpace")
            proposal.csv_expires_at = None
            dspace_item.last_modified_dspace = live_last_modified
            return {"status": "INVALIDATED_ALL", "invalidated_fields": [fp.field_name for fp in proposal.field_proposals], "loaded_fields": []}
        return {"status": "UNCHANGED", "invalidated_fields": [], "loaded_fields": []}

    current_status = proposal.status.name if proposal.status else ProposalStatus.DETECTADA
    if current_status in ProposalStatus.TERMINAL_STATES:
        return {"status": "TERMINAL", "invalidated_fields": [], "loaded_fields": []}
    loaded_fields: List[str] = []
    invalidated_fields: List[str] = []

    reconcilable_fps = [
        fp for fp in proposal.field_proposals
        if fp.field_name in DSPACE_RECONCILABLE_FIELDS and fp.field_status != "Rechazado" and not _normalize_field_value(fp.original_dspace_value) and _normalize_field_value(fp.final_value if fp.final_value is not None else fp.proposed_value)
    ]

    for fp in reconcilable_fps:
        if fp.field_status == "Invalidado":
            continue
        live_raw = live_fields.get(fp.field_name)
        live_norm = _normalize_field_value(live_raw)
        orig_norm = _normalize_field_value(fp.original_dspace_value)
        final_raw = fp.final_value if fp.final_value is not None else fp.proposed_value
        if fp.field_name == "dc.subject" and fp.rule_applied != "palabras_clave_por_valor" and isinstance(final_raw, str) and ", " in final_raw and "||" not in final_raw and not final_raw.startswith("["):
            final_raw = final_raw.split(", ")
        final_norm = _normalize_field_value(final_raw)

        # Caso A: Confirmación de carga desde Exportada
        if fp.field_status == "Cargado":
            if live_norm != final_norm:
                fp.field_status = "Invalidado"
                fp.updated_at = datetime.utcnow()
                invalidated_fields.append(fp.field_name)
                if on_field_invalidated:
                    on_field_invalidated(fp, live_raw)
            continue
        if current_status == ProposalStatus.EXPORTADA and fp.field_status in ("Aprobado", "Editado") and final_norm and live_norm == final_norm:
            fp.field_status = "Cargado"
            fp.updated_at = datetime.utcnow()
            loaded_fields.append(fp.field_name)
        # Caso B: Sin cambios en este campo
        elif live_norm == orig_norm and not live_norm:
            continue
        # Caso C: Conflicto externo específico en este campo
        elif live_norm or orig_norm:
            fp.field_status = "Invalidado"
            fp.updated_at = datetime.utcnow()
            invalidated_fields.append(fp.field_name)
            if on_field_invalidated:
                on_field_invalidated(fp, live_raw)

    if dspace_item and live_last_modified:
        dspace_item.last_modified_dspace = live_last_modified

    if not reconcilable_fps:
        return {"status": "UNCHANGED", "invalidated_fields": invalidated_fields, "loaded_fields": loaded_fields}

    all_invalidated = all(fp.field_status == "Invalidado" for fp in reconcilable_fps)
    approved_or_loaded = [fp for fp in reconcilable_fps if fp.field_status in ("Aprobado", "Editado", "Cargado")]
    all_loaded = bool(reconcilable_fps) and all(fp.field_status == "Cargado" for fp in reconcilable_fps)
    partial_loaded = bool(loaded_fields) and any(fp.field_status in ("Aprobado", "Editado") for fp in reconcilable_fps)

    if all_invalidated or (current_status == ProposalStatus.EXPORTADA and any(fp.field_status == "Invalidado" for fp in reconcilable_fps) and not any(fp.field_status in ("Aprobado", "Editado") for fp in reconcilable_fps)):
        transition_proposal(db, proposal, ProposalStatus.INVALIDADA, "Reconciliacion_todos_invalidados")
        proposal.csv_expires_at = None
        return {"status": "INVALIDATED_ALL", "invalidated_fields": invalidated_fields, "loaded_fields": loaded_fields}

    if current_status == ProposalStatus.EXPORTADA and all_loaded:
        transition_proposal(db, proposal, ProposalStatus.CERRADA, "Reconciliacion_carga_completa")
        proposal.csv_expires_at = None
        return {"status": "CLOSED_VERIFIED", "invalidated_fields": invalidated_fields, "loaded_fields": loaded_fields}

    if current_status == ProposalStatus.EXPORTADA and partial_loaded:
        transition_proposal(db, proposal, ProposalStatus.APROBADA, "Reconciliacion_carga_parcial")
        proposal.csv_expires_at = None
        return {"status": "PARTIAL_LOAD_REOPENED", "invalidated_fields": invalidated_fields, "loaded_fields": loaded_fields}

    if invalidated_fields:
        return {"status": "PARTIAL_INVALIDATED", "invalidated_fields": invalidated_fields, "loaded_fields": loaded_fields}

    return {"status": "NO_CONFLICT", "invalidated_fields": [], "loaded_fields": loaded_fields}


def transition_proposal(
    db: Session,
    proposal: EnrichmentProposal,
    target_status_name: str,
    trigger_event: str = "Actualizacion",
) -> Status:
    """
    Método único de transición de estado para EnrichmentProposal.
    Valida ALLOWED_TRANSITIONS y garantiza proposal.is_active = not target_status.is_terminal.
    """
    if target_status_name not in ProposalStatus.ALL or target_status_name not in EVENT_TARGETS.get(trigger_event, set()):
        raise InvalidStateTransitionError("Evento o destino de transición no permitido.")
    old_id = proposal.id_status
    old_status = proposal.status or (db.query(Status).filter(Status.id == old_id).first() if old_id else None)
    if old_status and old_status.name in ProposalStatus.TERMINAL_STATES:
        raise InvalidStateTransitionError("Una propuesta terminal no puede modificarse.")
    if old_status and old_status.name not in _EVENT_ORIGINS.get(trigger_event, set()):
        raise InvalidStateTransitionError("El evento no admite el estado de origen.")
    if old_status and old_status.name != target_status_name:
        allowed = ALLOWED_TRANSITIONS.get(old_status.name, set())
        if target_status_name not in allowed:
            raise InvalidStateTransitionError(
                f"Transición ilegal de '{old_status.name}' a '{target_status_name}' (evento: {trigger_event})."
            )

    target_status = get_or_create_status(db, target_status_name)
    proposal.is_active = not target_status.is_terminal
    if old_id != target_status.id:
        proposal.status = target_status
        proposal.id_status = target_status.id
        db.add(ProposalStatusHistory(
            id_proposal=proposal.id,
            from_status_id=old_id,
            to_status_id=target_status.id,
            trigger_event=trigger_event,
        ))
    return target_status


# Alias de compatibilidad
set_proposal_status = transition_proposal


def expire_stale_exported_proposals(
    db: Session,
    dspace_live_checker: Optional[Callable[[str], Optional[datetime]]] = None,
) -> int:
    """
    Regla Opción A para csv_expires_at:
    Si una propuesta en estado 'Exportada' supera csv_expires_at sin haberse cargado en DSpace,
    revalida last_modified_dspace y regresa automáticamente a 'Aprobada' para reexportación
    (o pasa a 'Invalidada' si el registro en DSpace fue modificado externamente).
    """
    now = datetime.utcnow()
    st_exportada = get_or_create_status(db, ProposalStatus.EXPORTADA)
    expired = (
        db.query(EnrichmentProposal)
        .filter(
            EnrichmentProposal.id_status == st_exportada.id,
            EnrichmentProposal.csv_expires_at.isnot(None),
            EnrichmentProposal.csv_expires_at <= now,
        )
        .all()
    )
    if not expired:
        return 0

    count = 0
    for prop in expired:
        prop = lock_proposal(db, prop)
        if prop.status.name != ProposalStatus.EXPORTADA or not prop.csv_expires_at or prop.csv_expires_at > now:
            continue
        dspace_item = prop.dspace_item
        invalidated = False
        if dspace_live_checker and dspace_item:
            live_mod, live_fields = parse_dspace_live_result(dspace_live_checker(dspace_item.uuid_dspace))
            if live_fields is None and live_mod is None:
                continue
            rec_res = reconcile_proposal_with_dspace(db, prop, live_mod, live_fields)
            if rec_res["status"] in ("INVALIDATED_ALL", "CLOSED_VERIFIED"):
                prop.csv_expires_at = None
                db.add(DSpaceSyncLog(
                    id_proposal=prop.id,
                    sync_type="Verification",
                    http_status_code=409 if rec_res["status"] == "INVALIDATED_ALL" else 200,
                    details_json={"reason": f"CSV_Expired_{rec_res['status']}", **rec_res},
                ))
                invalidated = True
        if not invalidated:
            if prop.status and prop.status.name == ProposalStatus.EXPORTADA:
                transition_proposal(db, prop, ProposalStatus.APROBADA, "Expiracion_CSV_reapertura_Aprobada")
            prop.csv_expires_at = None
            db.add(DSpaceSyncLog(
                id_proposal=prop.id,
                sync_type="Verification",
                http_status_code=200,
                details_json={"reason": "CSV_Expired_Returned_To_Aprobada"},
            ))
        count += 1

    db.commit()
    return count


def set_proposal_ui_estado(
    db: Session,
    proposal: EnrichmentProposal,
    ui_estado: str,
    trigger_event: str = "Actualizacion_UI",
) -> Status:
    v4_list = UI_TO_V4_ESTADOS.get(str(ui_estado).upper())
    if not v4_list:
        raise InvalidStateTransitionError("Estado de interfaz desconocido.")
    return set_proposal_status(db, proposal, v4_list[0], trigger_event=trigger_event)


def v4_to_ui_estado(proposal: EnrichmentProposal) -> str:
    st_name = proposal.status.name if proposal.status else ProposalStatus.DETECTADA
    return V4_TO_UI_ESTADO.get(st_name, "PENDIENTE")


def _parse_json_or_str(raw: Optional[str]) -> Any:
    if raw is None:
        return None
    s = raw.strip()
    if not s:
        return None
    if s[0] in ("[", "{"):
        try:
            return json.loads(s)
        except Exception:
            pass
    return raw


def _serialize_val(val: Any) -> Optional[str]:
    if val is None:
        return None
    if isinstance(val, (list, dict)):
        return json.dumps(val, ensure_ascii=False)
    return str(val)


def get_field_proposal(proposal: EnrichmentProposal, field_name: str) -> Optional[FieldProposal]:
    for fp in proposal.field_proposals:
        if fp.field_name == field_name:
            return fp
    return None


def upsert_field_proposal(
    db: Session,
    proposal: EnrichmentProposal,
    field_name: str,
    proposed_value: Any = None,
    original_dspace_value: Any = None,
    final_value: Any = None,
    source: Optional[str] = None,
    rule_applied: Optional[str] = None,
    field_status: Optional[str] = None,
    is_edited: Optional[bool] = None,
) -> FieldProposal:
    fp = get_field_proposal(proposal, field_name)
    prop_str = _serialize_val(proposed_value)
    orig_str = _serialize_val(original_dspace_value)
    final_str = _serialize_val(final_value) if final_value is not None else prop_str

    if fp:
        if prop_str is not None:
            fp.proposed_value = prop_str
        if orig_str is not None:
            fp.original_dspace_value = orig_str
        if final_value is not None:
            fp.final_value = final_str
        elif prop_str is not None and not fp.is_edited_by_curator:
            fp.final_value = prop_str
        if source is not None:
            fp.source = source
        if rule_applied is not None:
            fp.rule_applied = rule_applied
        if field_status is not None:
            fp.field_status = field_status
        if is_edited is not None:
            fp.is_edited_by_curator = is_edited
        fp.updated_at = datetime.utcnow()
        return fp

    fp = FieldProposal(
        id_proposal=proposal.id,
        field_name=field_name,
        original_dspace_value=orig_str,
        proposed_value=prop_str,
        final_value=final_str,
        source=source,
        rule_applied=rule_applied,
        field_status=field_status or "Pendiente",
        is_edited_by_curator=bool(is_edited) if is_edited is not None else False,
    )
    db.add(fp)
    proposal.field_proposals.append(fp)
    return fp


def find_proposal_by_identifier(db: Session, identifier: Any) -> Optional[EnrichmentProposal]:
    """Busca una propuesta por UUID de propuesta o por uuid_dspace."""
    if identifier is None:
        return None
    s = str(identifier).strip()
    try:
        uid = uuid.UUID(s)
        prop = db.query(EnrichmentProposal).filter(EnrichmentProposal.id == uid).first()
        if prop:
            return prop
    except Exception:
        pass

    item = db.query(DSpaceItem).filter(DSpaceItem.uuid_dspace == s).first()
    if not item:
        return None
    return (
        db.query(EnrichmentProposal)
        .filter(EnrichmentProposal.id_dspace_item == item.id)
        .order_by(EnrichmentProposal.is_active.desc(), EnrichmentProposal.proposal_number.desc())
        .first()
    )


def upsert_item_categories(
    db: Session,
    proposal_id: uuid.UUID,
    scheme: str,
    raw_items: Any,
    origin: str = "LLM",
) -> None:
    """Persiste clasificaciones OCDE/ODS exclusivamente en ItemCategory + CategoryCatalog (3NF)."""
    if not raw_items:
        return
    items_list = raw_items if isinstance(raw_items, list) else [raw_items]
    scheme_norm = str(scheme).strip().upper()
    if scheme_norm not in ("OCDE", "ODS"):
        return

    try:
        CategoryCatalog.__table__.create(bind=db.get_bind(), checkfirst=True)
    except Exception:
        pass

    existing_scheme_ids = [
        row[0]
        for row in db.query(ItemCategory.id)
        .join(CategoryCatalog, ItemCategory.id_category == CategoryCatalog.id)
        .filter(ItemCategory.id_proposal == proposal_id, CategoryCatalog.scheme == scheme_norm)
        .all()
    ]
    if existing_scheme_ids:
        db.query(ItemCategory).filter(ItemCategory.id.in_(existing_scheme_ids)).delete(synchronize_session=False)

    seen_cat_ids = set()
    priority = 0
    for raw in items_list:
        if priority >= 2:
            break
        if isinstance(raw, dict):
            if scheme_norm == "OCDE":
                code = raw.get("codigo_disciplina") or raw.get("codigo_subarea") or raw.get("codigo_area") or raw.get("code")
                name = raw.get("nombre_disciplina") or raw.get("nombre_subarea") or raw.get("nombre_area") or raw.get("name") or code
            else:
                code = raw.get("numero_ods") or raw.get("code")
                name = raw.get("nombre_ods") or raw.get("name") or code
            conf = raw.get("confidence_score")
        else:
            text_val = str(raw).strip()
            if not text_val:
                continue
            parts = text_val.split(None, 1)
            code = parts[0][:50] if parts else text_val[:50]
            name = text_val[:255]
            conf = None

        if not code:
            continue
        code_str = str(code).strip()[:50]
        name_str = str(name or code_str).strip()[:255]
        cat_uuid = uuid.uuid5(uuid.NAMESPACE_DNS, f"{scheme_norm}:{code_str}")
        if cat_uuid in seen_cat_ids:
            continue
        seen_cat_ids.add(cat_uuid)

        cat = db.query(CategoryCatalog).filter(CategoryCatalog.id == cat_uuid).first()
        if not cat:
            cat = CategoryCatalog(
                id=cat_uuid,
                code=code_str,
                name=name_str,
                scheme=scheme_norm,
                version="v1",
            )
            db.add(cat)
            db.flush()

        priority += 1
        db.add(ItemCategory(
            id_proposal=proposal_id,
            id_category=cat_uuid,
            origin=origin,
            priority_order=priority,
            confidence_score=float(conf) if conf is not None else None,
            is_approved=False,
        ))


def get_proposal_category_codes(db: Session, proposal: EnrichmentProposal) -> Dict[str, List[str]]:
    """Ordered current selections, not inferred by parsing display labels."""
    out = {"OCDE": [], "ODS": []}
    if not proposal.categories:
        return out
    rows = (db.query(ItemCategory, CategoryCatalog).join(CategoryCatalog, ItemCategory.id_category == CategoryCatalog.id)
            .filter(ItemCategory.id_proposal == proposal.id).order_by(ItemCategory.priority_order).all())
    for assignment, cat in rows:
        if cat.scheme in out and cat.code not in out[cat.scheme]:
            out[cat.scheme].append(cat.code)
    return out


def get_proposal_categories_by_scheme(
    db: Optional[Session],
    proposal: EnrichmentProposal,
    approved_only: bool = False,
) -> Dict[str, List[str]]:
    """Resuelve ItemCategory -> CategoryCatalog agrupado por esquema ('OCDE', 'ODS')."""
    out: Dict[str, List[str]] = {"OCDE": [], "ODS": []}
    cats_rel = getattr(proposal, "categories", None) or []
    if not cats_rel:
        return out

    filtered = [
        ic for ic in sorted(cats_rel, key=lambda c: getattr(c, "priority_order", 1))
        if (not approved_only or getattr(ic, "is_approved", False))
    ]
    if not filtered:
        return out

    sess = db or object_session(proposal)
    cat_map: Dict[uuid.UUID, CategoryCatalog] = {}
    if sess is not None:
        cat_ids = [ic.id_category for ic in filtered]
        for c in sess.query(CategoryCatalog).filter(CategoryCatalog.id.in_(cat_ids)).all():
            cat_map[c.id] = c

    for ic in filtered:
        cat = cat_map.get(ic.id_category)
        if not cat:
            continue
        if cat.code and cat.code not in (cat.name or ""):
            label = f"{cat.code} {cat.name}".strip()
        else:
            label = (cat.name or cat.code or "").strip()
        if label and cat.scheme in out and label not in out[cat.scheme]:
            out[cat.scheme].append(label)
    return out



def completeness_fields(proposal):
    """Independent original/proposed/approved/last verified sets; never count rejected data."""
    originals = set()
    proposed = set()
    approved = set()
    verified = set()
    rejected = proposal.status.name in (ProposalStatus.RECHAZADA, ProposalStatus.INVALIDADA)
    for fp in proposal.field_proposals:
        if fp.field_name not in TARGET_FIELDS:
            continue
        if _normalize_field_value(fp.original_dspace_value):
            originals.add(fp.field_name)
        if rejected or fp.field_status in ("Invalidado", "Rechazado"):
            continue
        if _normalize_field_value(fp.final_value if fp.final_value is not None else fp.proposed_value):
            proposed.add(fp.field_name)
            if fp.field_status in ("Aprobado", "Editado", "Cargado") and proposal.status.name in (ProposalStatus.APROBADA, ProposalStatus.EXPORTADA, ProposalStatus.CERRADA):
                approved.add(fp.field_name)
            if fp.field_status == "Cargado":
                verified.add(fp.field_name)
    if not rejected:
        cats = get_proposal_categories_by_scheme(object_session(proposal), proposal)
        for name, scheme in (("area_ocde", "OCDE"), ("area_ods", "ODS")):
            fp = next((f for f in proposal.field_proposals if f.field_name == name), None)
            if cats[scheme] and (not fp or fp.field_status not in ("Invalidado", "Rechazado")):
                proposed.add(name)
        fp = next((f for f in proposal.field_proposals if f.field_name == "dc.description.sponsorship"), None)
        if proposal.fundings and (not fp or fp.field_status not in ("Invalidado", "Rechazado")):
            proposed.add("dc.description.sponsorship")
    return {k: sorted(v) for k,v in {"original": originals, "proposed": proposed,
                                     "approved": approved, "verified": verified}.items()}

def proposal_to_queue_dict(proposal: EnrichmentProposal) -> Dict[str, Any]:
    item = proposal.dspace_item
    fmap = {fp.field_name: fp for fp in proposal.field_proposals}

    def val(name: str) -> Any:
        fp = fmap.get(name)
        if not fp:
            return None
        raw = fp.final_value if fp.final_value is not None else fp.proposed_value
        return _parse_json_or_str(raw)

    def orig(name: str) -> Optional[str]:
        fp = fmap.get(name)
        return fp.original_dspace_value if fp else None

    abs_fp = fmap.get("dc.description.abstract")
    meta_rec = val("metadatos_recuperados")
    if not isinstance(meta_rec, dict):
        meta_rec = {}

    kw = val("dc.subject")
    if isinstance(kw, str):
        kw = [k.strip() for k in (kw.split("||") if "||" in kw else kw.split(",")) if k.strip()]

    fund_list = [f.funding_agency for f in (proposal.fundings or []) if f.funding_agency]
    cats_by_scheme = get_proposal_categories_by_scheme(object_session(proposal), proposal)

    jobs_list = [j for j in (proposal.jobs or []) if hasattr(j, "created_at")] if isinstance(proposal.jobs, (list, tuple)) else []
    last_job = sorted(jobs_list, key=lambda j: j.created_at or datetime.min, reverse=True)[0] if jobs_list else None
    sources = sorted({fp.source for fp in (proposal.field_proposals or []) if getattr(fp, "source", None)}) if isinstance(proposal.field_proposals, (list, tuple)) else []

    return {
        "id": str(proposal.id),
        "proposal_number": proposal.proposal_number,
        "dspace_uuid": item.uuid_dspace if item else "",
        "doi": (item.doi if item else None) or val("dc.identifier.doi"),
        "titulo": item.title if item else None,
        "tipo_recurso": val("tipo_recurso"),
        "tipo_falencia": val("tipo_falencia"),
        "estado": v4_to_ui_estado(proposal),
        "estado_v4": proposal.status.name if proposal.status else None,
        "fuente_enriquecimiento": ", ".join(sources) if sources else meta_rec.get("best_source"),
        "abstract_enriquecido": val("dc.description.abstract"),
        "is_edited_by_curator": any(fp.is_edited_by_curator for fp in proposal.field_proposals),
        "batch_filename": next((log.batch_filename for log in sorted(proposal.sync_logs, key=lambda l: l.synced_at, reverse=True) if log.sync_type == "Export_CSV"), None),
        "resumen_original": orig("dc.description.abstract"),
        "original_fields": {k: orig(k) for k in DSPACE_RECONCILABLE_FIELDS},
        "editable_fields": [k for k in ("dc.identifier.doi", *TARGET_FIELDS, "dc.rights.uri")
                            if not _normalize_field_value(orig(k)) and
                            (k not in fmap or fmap[k].field_status not in ("Invalidado", "Cargado", "Rechazado"))],
        "category_codes": get_proposal_category_codes(object_session(proposal), proposal) if object_session(proposal) else {"OCDE": [], "ODS": []},
        "completeness_fields": completeness_fields(proposal),
        "palabras_clave": kw,
        "fuente_financiamiento": fund_list or None,
        "derechos_acceso": val("dc.rights.accessRights") or orig("dc.rights.accessRights"),
        "licencia": val("dc.rights.uri") or orig("dc.rights.uri"),
        "area_ocde": cats_by_scheme["OCDE"] or None,
        "area_ods": cats_by_scheme["ODS"] or None,
        "metadatos_recuperados": {**meta_rec, "abstract": val("dc.description.abstract"), "keywords": kw,
                                    "funding": fund_list, "area_ocde": cats_by_scheme["OCDE"], "area_ods": cats_by_scheme["ODS"],
                                    "access_rights": val("dc.rights.accessRights"), "license": val("dc.rights.uri")},
        "intentos": sum(j.retry_count for j in proposal.jobs) if proposal.jobs else 0,
        "mensaje_error": last_job.last_error if last_job else None,
        "created_at": proposal.created_at.isoformat() if proposal.created_at else None,
        "updated_at": proposal.updated_at.isoformat() if proposal.updated_at else None,
    }


def save_metrics_snapshot(resultado_metricas: Dict[str, Any]) -> Dict[str, Any]:
    history = load_metrics_history(limit=200)
    entry = {
        "id": len(history) + 1,
        "fecha": datetime.utcnow().isoformat(),
        "total_revisados": resultado_metricas.get("total_revisados", 0),
        "total_valid_resource_types": resultado_metricas.get("total_valid_resource_types", 0),
        "total_candidatos_detectados": resultado_metricas.get("total_candidatos_detectados"),
        "total_objetivo_incompletos": resultado_metricas.get("total_objetivo_incompletos"),
        "completitud_objetivo": resultado_metricas.get("completitud_objetivo"),
        "total_sin_title": resultado_metricas.get("total_sin_title", 0),
        "total_sin_abstract": resultado_metricas.get("total_sin_abstract", 0),
        "total_no_abstract_disponible": resultado_metricas.get("total_no_abstract_disponible", 0),
        "total_missing_abs_org_art": resultado_metricas.get("total_missing_abs_org_art", 0),
        "total_sin_doi": resultado_metricas.get("total_sin_doi", 0),
        "total_sin_subjects": resultado_metricas.get("total_sin_subjects", 0),
        "total_sin_financiamiento": resultado_metricas.get("total_sin_financiamiento", 0),
        "total_pub_sin_doi_sin_abs": resultado_metricas.get("total_pub_sin_doi_sin_abs", 0),
        "total_sin_abstract_con_doi": resultado_metricas.get("total_sin_abstract_con_doi", 0),
        "total_sin_doi_ni_abstract": resultado_metricas.get("total_sin_doi_ni_abstract", 0),
    }
    history.insert(0, entry)
    try:
        import tempfile
        folder = os.path.dirname(METRICS_HISTORY_FILE) or "."
        os.makedirs(folder, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=folder, delete=False) as f:
            json.dump(history[:200], f, ensure_ascii=False)
            temp = f.name
        os.replace(temp, METRICS_HISTORY_FILE)
    except Exception:
        pass
    return entry


def load_metrics_history(limit: int = 30) -> List[Dict[str, Any]]:
    if not os.path.exists(METRICS_HISTORY_FILE):
        return []
    try:
        with open(METRICS_HISTORY_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return data[:limit]
    except Exception:
        pass
    return []
