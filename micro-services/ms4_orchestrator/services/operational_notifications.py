"""RF-37: bounded operational notices; deliberately separate from MS3 audit."""
from datetime import datetime, timedelta, timezone
from sqlalchemy.orm import Session
from models import EnrichmentProposal, ProposalStatusHistory, Status, ProposalStatus, Job, CampaignRun
from services.publication_access import scope_publications

STATE_MESSAGES = {
    ProposalStatus.COINCIDENCIA_DUDOSA: ("warning", "Coincidencia bibliográfica requiere revisión."),
    ProposalStatus.EN_REVISION: ("info", "Metadatos disponibles para revisión."),
    ProposalStatus.APROBADA: ("success", "Propuesta aprobada."),
    ProposalStatus.RECHAZADA: ("warning", "Propuesta rechazada."),
    ProposalStatus.INVALIDADA: ("warning", "Propuesta invalidada por cambios en DSpace."),
    ProposalStatus.EXPORTADA: ("info", "Propuesta exportada para carga en DSpace."),
    ProposalStatus.CERRADA: ("success", "Carga verificada en DSpace."),
}
CAMPAIGN_MESSAGES = {
    "SCANNING": ("info", "Campaña de enriquecimiento: escaneo en curso."),
    "ENRICHING": ("info", "Campaña de enriquecimiento en curso."),
    "STOPPING": ("warning", "Se solicitó detener la campaña."),
    "STOPPED": ("warning", "Campaña detenida."),
    "COMPLETED": ("success", "Campaña de enriquecimiento finalizada."),
    "ERROR": ("error", "La campaña de enriquecimiento presentó un error."),
}


def _notice(event_id, at, level, message):
    return {"id": str(event_id), "timestamp": at.replace(tzinfo=timezone.utc).isoformat(),
            "level": level, "message": message}


def list_operational_notifications(db: Session, claims: dict, limit: int = 20):
    """Last 7 days. Academics only active, recently verified own publications.

    No audit actor, rejection reason, raw exception, prompt, credentials, or
    source payload is ever returned. Campaign details are staff-only.
    """
    cutoff = datetime.utcnow() - timedelta(days=7)
    limit = max(1, min(limit, 50))
    events = []
    visible_ids = scope_publications(db.query(EnrichmentProposal.id), claims)
    job_rows = (db.query(Job, EnrichmentProposal).join(EnrichmentProposal, Job.id_proposal == EnrichmentProposal.id)
                .filter(Job.id_proposal.in_(visible_ids), Job.status.in_(("Reintentando", "Fallido")), Job.updated_at >= cutoff)
                .order_by(Job.updated_at.desc()).limit(limit).all())
    stage_labels = {"Recuperacion": "recuperación", "Clasificacion": "clasificación", "Verificacion": "verificación"}
    for job, prop in job_rows:
        stage = stage_labels.get(job.stage, "procesamiento")
        source = job.source if job.source in {"Crossref", "OpenAlex", "Semantic Scholar", "Europe PMC", "Unpaywall"} else None
        if source:
            stage += f" ({source})"
        prefix = "Reintento de" if job.status == "Reintentando" else "Error de"
        n = _notice(f"job:{job.id}", job.updated_at, "warning" if job.status == "Reintentando" else "error",
                    f"{prefix} {stage}. {prop.dspace_item.title or 'Publicación sin título'}")
        events.append(n)
    history = (db.query(ProposalStatusHistory, EnrichmentProposal, Status)
               .join(EnrichmentProposal, ProposalStatusHistory.id_proposal == EnrichmentProposal.id)
               .join(Status, ProposalStatusHistory.to_status_id == Status.id)
               .filter(ProposalStatusHistory.id_proposal.in_(visible_ids), Status.name.in_(STATE_MESSAGES),
                       ProposalStatusHistory.changed_at >= cutoff)
               .order_by(ProposalStatusHistory.changed_at.desc()).limit(limit).all())
    for event, prop, state in history:
        level, message = STATE_MESSAGES[state.name]
        events.append(_notice(f"state:{event.id}", event.changed_at, level,
                              f"{message} {prop.dspace_item.title or 'Publicación sin título'}"))
    if claims.get("normalized_role") in ("Admin", "Curador_VRIIC"):
        for campaign in (db.query(CampaignRun).filter(CampaignRun.updated_at >= cutoff,
                         CampaignRun.status.in_(CAMPAIGN_MESSAGES)).order_by(CampaignRun.updated_at.desc()).limit(limit).all()):
            level, message = CAMPAIGN_MESSAGES[campaign.status]
            progress = campaign.progress or {}
            if campaign.status == "COMPLETED" and progress.get("failed_count", 0):
                level, message = "warning", "Campaña finalizada con publicaciones que requieren revisión por errores."
            events.append(_notice(f"campaign:{campaign.id}", campaign.updated_at, level, message))
    return sorted(events, key=lambda n: (n["timestamp"], n["id"]), reverse=True)[:limit]
