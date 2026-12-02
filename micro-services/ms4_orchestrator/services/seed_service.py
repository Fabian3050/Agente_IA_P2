import os
from sqlalchemy.orm import Session
from models import Status, ProposalStatus


def seed_statuses(db: Session) -> int:
    """Siembra los 10 estados formales del ciclo de vida v4 en MS4."""
    statuses_data = [
        (ProposalStatus.DETECTADA, False, "El monitoreo detecta campos vacíos en DSpace-CRIS sin propuesta activa previa."),
        (ProposalStatus.EN_RECUPERACION, False, "Consultas asíncronas iniciadas a las APIs externas científicas (MS1)."),
        (ProposalStatus.COINCIDENCIA_DUDOSA, False, "Similitud textual no alcanza el umbral de certidumbre o candidatos ambiguos."),
        (ProposalStatus.EN_CLASIFICACION, False, "Inferencia semántica en proceso con LLM local Ollama para OCDE y ODS (MS2)."),
        (ProposalStatus.EN_REVISION, False, "Propuesta consolidada y trazable disponible en panel web para curaduría humana."),
        (ProposalStatus.INVALIDADA, True, "El registro original en DSpace-CRIS fue alterado externamente antes/durante la curaduría."),
        (ProposalStatus.RECHAZADA, True, "El curador desestimó la propuesta registrando el motivo en auditoría."),
        (ProposalStatus.APROBADA, False, "El curador aprobó o editó los campos validados de la propuesta."),
        (ProposalStatus.EXPORTADA, False, "Metadatos aprobados agrupados en lote CSV seguro con cero celdas vacías."),
        (ProposalStatus.CERRADA, True, "Propuesta finalizada exitosamente en su ciclo operativo o archivada."),
    ]

    count = 0
    for name, is_terminal, desc in statuses_data:
        existing = db.query(Status).filter(Status.name == name).first()
        if not existing:
            db.add(Status(name=name, is_terminal=is_terminal, description=desc))
            count += 1
        elif existing.is_terminal != is_terminal:
            existing.is_terminal = is_terminal
    db.commit()
    return count


def run_full_seeding(db: Session) -> dict:
    s_count = seed_statuses(db)
    return {
        "statuses_created": s_count
    }
