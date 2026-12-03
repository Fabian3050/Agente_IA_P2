import json
import os
import uuid
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional
from sqlalchemy.orm import Session

from models import (
    DSpaceItem, EnrichmentProposal, ProposalStatusHistory,
    Status, ProposalStatus, FieldProposal, ProposalFunding,
    ItemCategory, Job, DSpaceSyncLog
)

METRICS_HISTORY_FILE = "/tmp/dspace_metrics_history.json"

V4_TO_UI_ESTADO = {
    ProposalStatus.DETECTADA: "PENDIENTE",
    ProposalStatus.EN_RECUPERACION: "EN_PROCESO",
    ProposalStatus.EN_CLASIFICACION: "EN_PROCESO",
    ProposalStatus.COINCIDENCIA_DUDOSA: "PENDIENTE_VALIDACION",
    ProposalStatus.EN_REVISION: "ENRIQUECIDO",
    ProposalStatus.APROBADA: "COMPLETO",
    ProposalStatus.EXPORTADA: "SINCRONIZADO_DSPACE",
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
    "SINCRONIZADO_DSPACE": [ProposalStatus.EXPORTADA, ProposalStatus.CERRADA],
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
        ProposalStatus.EN_REVISION,
        ProposalStatus.RECHAZADA,
        ProposalStatus.INVALIDADA,
    },
    ProposalStatus.EN_REVISION: {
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


def get_or_create_status(db: Session, name: str) -> Status:
    st = db.query(Status).filter(Status.name == name).first()
    if not st:
        st = Status(
            name=name,
            is_terminal=name in ProposalStatus.TERMINAL_STATES,
            description=f"Estado {name}",
        )
        db.add(st)
        db.commit()
        db.refresh(st)
    return st


CSV_EXPIRATION_DAYS = int(os.getenv("CSV_EXPIRATION_DAYS", "7"))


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
    old_id = proposal.id_status
    old_status = proposal.status or (db.query(Status).filter(Status.id == old_id).first() if old_id else None)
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
        dspace_item = prop.dspace_item
        invalidated = False
        if dspace_live_checker and dspace_item:
            live_mod = dspace_live_checker(dspace_item.uuid_dspace)
            if live_mod and dspace_item.last_modified_dspace and live_mod != dspace_item.last_modified_dspace:
                transition_proposal(db, prop, ProposalStatus.INVALIDADA, "Expiracion_CSV_invalidada_DSpace")
                prop.csv_expires_at = None
                db.add(DSpaceSyncLog(
                    id_proposal=prop.id,
                    sync_type="Verification",
                    http_status_code=409,
                    details_json={"reason": "CSV_Expired_Invalidated_DSpace"},
                ))
                invalidated = True
        if not invalidated:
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
    v4_list = UI_TO_V4_ESTADOS.get(str(ui_estado).upper(), [ProposalStatus.DETECTADA])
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
        kw = [k.strip() for k in kw.split(",") if k.strip()]

    fund_list = [f.funding_agency for f in proposal.fundings if f.funding_agency]
    if not fund_list:
        spon = val("dc.description.sponsorship")
        if isinstance(spon, list):
            fund_list = spon
        elif isinstance(spon, str) and spon.strip():
            fund_list = [spon.strip()]

    jobs_list = [j for j in (proposal.jobs or []) if hasattr(j, "created_at")] if isinstance(proposal.jobs, (list, tuple)) else []
    last_job = sorted(jobs_list, key=lambda j: j.created_at or datetime.min, reverse=True)[0] if jobs_list else None
    sources = sorted({fp.source for fp in (proposal.field_proposals or []) if getattr(fp, "source", None)}) if isinstance(proposal.field_proposals, (list, tuple)) else []

    return {
        "id": str(proposal.id),
        "dspace_uuid": item.uuid_dspace if item else "",
        "doi": item.doi if item else None,
        "titulo": item.title if item else None,
        "tipo_recurso": val("tipo_recurso"),
        "tipo_falencia": val("tipo_falencia"),
        "estado": v4_to_ui_estado(proposal),
        "estado_v4": proposal.status.name if proposal.status else None,
        "fuente_enriquecimiento": ", ".join(sources) if sources else meta_rec.get("best_source"),
        "abstract_enriquecido": abs_fp.final_value or abs_fp.proposed_value if abs_fp else None,
        "resumen_original": orig("dc.description.abstract"),
        "palabras_clave": kw,
        "fuente_financiamiento": fund_list or None,
        "derechos_acceso": val("dc.rights.accessRights") or orig("dc.rights.accessRights"),
        "licencia": val("dc.rights.uri") or orig("dc.rights.uri"),
        "area_ocde": val("area_ocde"),
        "area_ods": val("area_ods"),
        "metadatos_recuperados": meta_rec or None,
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
        "total_sin_title": resultado_metricas.get("total_sin_title", 0),
        "total_sin_abstract": resultado_metricas.get("total_sin_abstract", 0),
        "total_no_abstract_disponible": resultado_metricas.get("total_no_abstract_disponible", 0),
        "total_missing_abs_org_art": resultado_metricas.get("total_missing_abs_org_art", 0),
        "total_sin_doi": resultado_metricas.get("total_sin_doi", 0),
        "total_sin_subjects": resultado_metricas.get("total_sin_subjects", 0),
        "total_pub_sin_doi_sin_abs": resultado_metricas.get("total_pub_sin_doi_sin_abs", 0),
        "total_sin_abstract_con_doi": resultado_metricas.get("total_sin_abstract_con_doi", 0),
        "total_sin_doi_ni_abstract": resultado_metricas.get("total_sin_doi_ni_abstract", 0),
    }
    history.insert(0, entry)
    try:
        with open(METRICS_HISTORY_FILE, "w", encoding="utf-8") as f:
            json.dump(history[:200], f, ensure_ascii=False)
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
