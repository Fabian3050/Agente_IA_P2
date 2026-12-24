import os
import sys
import uuid
from datetime import datetime
from typing import Optional, Dict
from pydantic import BaseModel, Field
from sqlalchemy import (
    Column, Integer, String, Text, DateTime, Float, Boolean, JSON,
    ForeignKey, Index, CheckConstraint, UniqueConstraint, Uuid
)
from sqlalchemy.orm import relationship

try:
    from common.database import Base
except ImportError:
    _micro_services_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    if _micro_services_dir not in sys.path:
        sys.path.insert(0, _micro_services_dir)
    from common.database import Base


class ProposalStatus:
    DETECTADA = "Detectada"
    EN_RECUPERACION = "En_recuperacion"
    COINCIDENCIA_DUDOSA = "Coincidencia_dudosa"
    EN_CLASIFICACION = "En_clasificacion"
    EN_REVISION = "En_revision"
    INVALIDADA = "Invalidada"
    RECHAZADA = "Rechazada"
    APROBADA = "Aprobada"
    EXPORTADA = "Exportada"
    CERRADA = "Cerrada"

    ACTIVE_STATES = [
        DETECTADA,
        EN_RECUPERACION,
        COINCIDENCIA_DUDOSA,
        EN_CLASIFICACION,
        EN_REVISION,
        APROBADA,
        EXPORTADA,
    ]
    TERMINAL_STATES = [INVALIDADA, RECHAZADA, CERRADA]
    ALL = ACTIVE_STATES + TERMINAL_STATES


class Status(Base):
    __tablename__ = "status"
    __table_args__ = {"schema": "ms4_orchestrator", "extend_existing": True}

    id = Column(Uuid, primary_key=True, default=uuid.uuid4)
    name = Column(String(50), unique=True, nullable=False, index=True)
    is_terminal = Column(Boolean, default=False, nullable=False)
    description = Column(String(255), nullable=True)

    proposals = relationship("EnrichmentProposal", back_populates="status")


class DSpaceItem(Base):
    __tablename__ = "dspace_item"
    __table_args__ = {"schema": "ms4_orchestrator", "extend_existing": True}

    id = Column(Uuid, primary_key=True, default=uuid.uuid4)
    uuid_dspace = Column(String(100), unique=True, nullable=False, index=True)
    doi = Column(String(150), nullable=True, index=True)
    title = Column(String(1000), nullable=True)
    last_modified_dspace = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    proposals = relationship(
        "EnrichmentProposal",
        back_populates="dspace_item",
        cascade="all, delete-orphan",
        order_by="EnrichmentProposal.proposal_number",
    )


    author_identities = relationship(
        "DSpacePublicationAuthor", back_populates="dspace_item",
        cascade="all, delete-orphan",
    )


class DSpacePublicationAuthor(Base):
    """Asociación de autoría verificada en DSpace, no editable por curaduría."""
    __tablename__ = "dspace_publication_author"
    __table_args__ = (
        CheckConstraint("identity_type IN ('orcid', 'person')", name="ck_author_identity_type"),
        Index("ix_dspace_author_lookup", "identity_type", "identity_value", "verified_at"),
        {"schema": "ms4_orchestrator", "extend_existing": True},
    )

    id_dspace_item = Column(
        Uuid, ForeignKey("ms4_orchestrator.dspace_item.id", ondelete="CASCADE"),
        primary_key=True,
    )
    identity_type = Column(String(10), primary_key=True)
    identity_value = Column(String(36), primary_key=True)
    source_person_uuid = Column(String(36), nullable=True)
    verified_at = Column(DateTime, nullable=False)
    dspace_item = relationship("DSpaceItem", back_populates="author_identities")


class DSpaceAuthorIndexSnapshot(Base):
    """Marca temporal persistente del último escaneo completo (fila única)."""
    __tablename__ = "dspace_author_index_snapshot"
    __table_args__ = {"schema": "ms4_orchestrator", "extend_existing": True}
    id = Column(Integer, primary_key=True)
    verified_at = Column(DateTime, nullable=False)


class EnrichmentProposal(Base):
    __tablename__ = "enrichment_proposal"
    __table_args__ = (
        UniqueConstraint("id_dspace_item", "proposal_number", name="uq_item_proposal_number"),
        Index(
            "uq_one_active_proposal_per_item",
            "id_dspace_item",
            unique=True,
            postgresql_where=(Column("is_active") == True),  # noqa: E712
            sqlite_where=(Column("is_active") == True),  # noqa: E712
        ),
        {"schema": "ms4_orchestrator", "extend_existing": True},
    )

    id = Column(Uuid, primary_key=True, default=uuid.uuid4)
    id_dspace_item = Column(
        Uuid,
        ForeignKey("ms4_orchestrator.dspace_item.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    id_status = Column(
        Uuid,
        ForeignKey("ms4_orchestrator.status.id"),
        nullable=False,
        index=True,
    )
    proposal_number = Column(Integer, default=1, nullable=False)
    is_active = Column(Boolean, default=True, nullable=False, index=True)
    csv_expires_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    dspace_item = relationship("DSpaceItem", back_populates="proposals")
    status = relationship("Status", back_populates="proposals")
    status_history = relationship(
        "ProposalStatusHistory",
        back_populates="proposal",
        cascade="all, delete-orphan",
        order_by="ProposalStatusHistory.changed_at",
    )
    field_proposals = relationship("FieldProposal", back_populates="proposal", cascade="all, delete-orphan")
    fundings = relationship("ProposalFunding", back_populates="proposal", cascade="all, delete-orphan")
    categories = relationship("ItemCategory", back_populates="proposal", cascade="all, delete-orphan")
    jobs = relationship("Job", back_populates="proposal", cascade="all, delete-orphan")
    sync_logs = relationship("DSpaceSyncLog", back_populates="proposal", cascade="all, delete-orphan")


class ProposalStatusHistory(Base):
    __tablename__ = "proposal_status_history"
    __table_args__ = {"schema": "ms4_orchestrator", "extend_existing": True}

    id = Column(Uuid, primary_key=True, default=uuid.uuid4)
    id_proposal = Column(
        Uuid,
        ForeignKey("ms4_orchestrator.enrichment_proposal.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    from_status_id = Column(Uuid, ForeignKey("ms4_orchestrator.status.id"), nullable=True)
    to_status_id = Column(Uuid, ForeignKey("ms4_orchestrator.status.id"), nullable=False, index=True)
    trigger_event = Column(String(100), nullable=False)
    changed_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)

    proposal = relationship("EnrichmentProposal", back_populates="status_history")
    from_status = relationship("Status", foreign_keys=[from_status_id])
    to_status = relationship("Status", foreign_keys=[to_status_id])


class FieldProposal(Base):
    __tablename__ = "field_proposal"
    __table_args__ = (
        UniqueConstraint("id_proposal", "field_name", name="uq_proposal_field_name"),
        CheckConstraint(
            "field_status IN ('Pendiente', 'Aprobado', 'Editado', 'Rechazado', 'Invalidado', 'Cargado')",
            name="ck_field_proposal_status",
        ),
        {"schema": "ms4_orchestrator", "extend_existing": True},
    )

    id = Column(Uuid, primary_key=True, default=uuid.uuid4)
    id_proposal = Column(
        Uuid,
        ForeignKey("ms4_orchestrator.enrichment_proposal.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    field_name = Column(String(100), nullable=False)
    original_dspace_value = Column(Text, nullable=True)
    proposed_value = Column(Text, nullable=True)
    final_value = Column(Text, nullable=True)
    source = Column(String(100), nullable=True)
    rule_applied = Column(String(255), nullable=True)
    field_status = Column(String(30), default="Pendiente", nullable=False, index=True)
    is_edited_by_curator = Column(Boolean, default=False, nullable=False)
    retrieved_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    proposal = relationship("EnrichmentProposal", back_populates="field_proposals")


class ProposalFunding(Base):
    __tablename__ = "proposal_funding"
    __table_args__ = {"schema": "ms4_orchestrator", "extend_existing": True}

    id = Column(Uuid, primary_key=True, default=uuid.uuid4)
    id_proposal = Column(
        Uuid,
        ForeignKey("ms4_orchestrator.enrichment_proposal.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    funding_agency = Column(String(255), nullable=False)
    funding_id = Column(String(100), nullable=True)
    funding_grant_number = Column(String(100), nullable=True)
    source = Column(String(100), nullable=False)
    is_approved = Column(Boolean, default=False, nullable=False)
    is_edited_by_curator = Column(Boolean, default=False, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    proposal = relationship("EnrichmentProposal", back_populates="fundings")


class ItemCategory(Base):
    __tablename__ = "item_category"
    __table_args__ = (
        CheckConstraint("origin IN ('LLM', 'Curador')", name="ck_item_category_origin"),
        CheckConstraint("priority_order IN (1, 2)", name="ck_item_category_priority"),
        {"schema": "ms4_orchestrator", "extend_existing": True},
    )

    id = Column(Uuid, primary_key=True, default=uuid.uuid4)
    id_proposal = Column(
        Uuid,
        ForeignKey("ms4_orchestrator.enrichment_proposal.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # Referencia lógica a ms2_classification.category.id (FK física en schema_v4.sql)
    id_category = Column(Uuid, nullable=False, index=True)
    origin = Column(String(20), nullable=False)
    priority_order = Column(Integer, nullable=False)
    confidence_score = Column(Float, nullable=True)
    is_approved = Column(Boolean, default=False, nullable=False)

    proposal = relationship("EnrichmentProposal", back_populates="categories")


class CategoryCatalog(Base):
    """Referencia de lectura/escritura a ms2_classification.category para resolver ItemCategory."""
    __tablename__ = "category"
    __table_args__ = {"schema": "ms2_classification", "extend_existing": True}

    id = Column(Uuid, primary_key=True, default=uuid.uuid4)
    code = Column(String(50), nullable=False)
    name = Column(String(255), nullable=False)
    scheme = Column(String(20), nullable=False)
    version = Column(String(20), nullable=False, default="v1")
    description = Column(Text, nullable=True)


class Job(Base):
    __tablename__ = "job"
    __table_args__ = (
        CheckConstraint(
            "stage IN ('Recuperacion', 'Clasificacion', 'Verificacion')",
            name="ck_job_stage",
        ),
        CheckConstraint(
            "status IN ('Pendiente', 'En_Progreso', 'Reintentando', 'Fallido', 'Completado')",
            name="ck_job_status",
        ),
        {"schema": "ms4_orchestrator", "extend_existing": True},
    )

    id = Column(Uuid, primary_key=True, default=uuid.uuid4)
    id_proposal = Column(
        Uuid,
        ForeignKey("ms4_orchestrator.enrichment_proposal.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    stage = Column(String(50), nullable=False, index=True)
    source = Column(String(100), nullable=True, index=True)
    status = Column(String(30), default="Pendiente", nullable=False, index=True)
    retry_count = Column(Integer, default=0, nullable=False)
    max_retries = Column(Integer, default=3, nullable=False)
    last_error = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    proposal = relationship("EnrichmentProposal", back_populates="jobs")


class DSpaceSyncLog(Base):
    __tablename__ = "dspace_sync_log"
    __table_args__ = (
        CheckConstraint("sync_type IN ('Export_CSV', 'Verification')", name="ck_sync_type"),
        {"schema": "ms4_orchestrator", "extend_existing": True},
    )

    id = Column(Uuid, primary_key=True, default=uuid.uuid4)
    id_proposal = Column(
        Uuid,
        ForeignKey("ms4_orchestrator.enrichment_proposal.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    batch_filename = Column(String(255), nullable=True)
    http_status_code = Column(Integer, nullable=True)
    sync_type = Column(String(50), nullable=False)
    details_json = Column(JSON, nullable=True)
    synced_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    proposal = relationship("EnrichmentProposal", back_populates="sync_logs")


class OutboxEvent(Base):
    __tablename__ = "outbox_event"
    __table_args__ = (
        CheckConstraint(
            "status IN ('Pendiente', 'Enviado', 'Fallido')",
            name="ck_outbox_event_status",
        ),
        {"schema": "ms4_orchestrator", "extend_existing": True},
    )

    id = Column(Uuid, primary_key=True, default=uuid.uuid4)
    event_id = Column(Uuid, unique=True, nullable=False, default=uuid.uuid4, index=True)
    event_type = Column(String(50), nullable=False, default="AUDIT_LOG")
    payload = Column(JSON, nullable=False)
    status = Column(String(20), nullable=False, default="Pendiente", index=True)
    retry_count = Column(Integer, nullable=False, default=0)
    last_error = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    processed_at = Column(DateTime, nullable=True)


# =============================================================================
# ESQUEMAS PYDANTIC (DTOs)
# =============================================================================

class DetectItemRequest(BaseModel):
    uuid_dspace: str
    doi: Optional[str] = Field(default=None, max_length=512)
    title: Optional[str] = Field(default=None, max_length=1000)
    last_modified_dspace: Optional[datetime] = None
    force_reprocess: bool = False
    original_fields: Optional[Dict[str, Optional[str]]] = None


class CurateDecisionRequest(BaseModel):
    user_id: Optional[uuid.UUID] = None
    decision: str = Field(description="'Aprobar', 'Rechazar' o 'Editar'")
    edited_fields: Optional[Dict[str, str | list[str]]] = None
    rejection_reason: Optional[str] = Field(default=None, max_length=4000)
    dspace_live_last_modified: Optional[datetime] = None
    dspace_live_fields: Optional[Dict[str, Optional[str]]] = None
class CampaignScheduleRun(Base):
    """Registro persistente de la campaña calendarizada por año."""
    __tablename__ = "campaign_schedule_run"
    __table_args__ = {"schema": "ms4_orchestrator", "extend_existing": True}
    year = Column(Integer, primary_key=True)
    completed_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class CampaignRun(Base):
    """Checkpoint durable de cada ejecución, independiente del calendario anual."""
    __tablename__ = "campaign_run"
    __table_args__ = {"schema": "ms4_orchestrator", "extend_existing": True}
    id = Column(Uuid, primary_key=True, default=uuid.uuid4)
    status = Column(String(30), nullable=False, index=True)
    config = Column(JSON, nullable=False)
    progress = Column(JSON, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)
