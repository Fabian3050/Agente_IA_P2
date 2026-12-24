import os
import sys
import uuid
from datetime import datetime
from typing import Optional, List, Dict, Any
from sqlalchemy import Column, Integer, String, Float, Boolean, JSON, DateTime, ForeignKey, Uuid
from sqlalchemy.orm import relationship
from pydantic import BaseModel, Field

try:
    from common.database import Base
except ImportError:
    _micro_services_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    if _micro_services_dir not in sys.path:
        sys.path.insert(0, _micro_services_dir)
    from common.database import Base

try:
    from models.metadata_model import MetadataResponse
except ImportError:
    _ms1_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    if _ms1_dir not in sys.path:
        sys.path.insert(0, _ms1_dir)
    from models.metadata_model import MetadataResponse


# =============================================================================
# MODELOS SQLALCHEMY PROPIETARIOS DE MS1
# =============================================================================

class ExternalAPISource(Base):
    __tablename__ = "external_api_source"
    __table_args__ = {"schema": "ms1_retrieval", "extend_existing": True}

    id = Column(Uuid, primary_key=True, default=uuid.uuid4)
    name = Column(String(100), unique=True, nullable=False)
    base_url = Column(String(255), nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)

    matches = relationship(lambda: CandidateMatch, back_populates="external_source")


class CandidateMatch(Base):
    __tablename__ = "candidate_match"
    __table_args__ = {"schema": "ms1_retrieval", "extend_existing": True}

    id = Column(Uuid, primary_key=True, default=uuid.uuid4)
    id_proposal = Column(Uuid, nullable=False, index=True)
    id_external_source = Column(Uuid, ForeignKey("ms1_retrieval.external_api_source.id"), nullable=False)
    candidate_doi = Column(String(150), nullable=True)
    match_score = Column(Float, nullable=True)
    query_result = Column(String(50), nullable=False)
    raw_metadata_json = Column(JSON, nullable=True)
    retrieved_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    external_source = relationship(lambda: ExternalAPISource, back_populates="matches", overlaps="external_source,matches")


class ProcessedQueueMessage(Base):
    __tablename__ = "processed_queue_message"
    __table_args__ = {"schema": "ms1_retrieval", "extend_existing": True}

    job_id = Column(Uuid, primary_key=True)
    proposal_id = Column(Uuid, nullable=False, index=True)
    status = Column(String(30), nullable=False, default="En_Progreso")
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class QueueResponse(Base):
    __tablename__ = "queue_response"
    __table_args__ = {"schema": "ms1_retrieval", "extend_existing": True}
    job_id = Column(Uuid, primary_key=True)
    payload = Column(JSON, nullable=False)


# =============================================================================
# ESQUEMAS PYDANTIC (DTOs)
# =============================================================================

class RetrievalRequest(BaseModel):
    proposal_id: Optional[uuid.UUID] = Field(default=None, description="UUID de EnrichmentProposal en MS4")
    item_id: Optional[uuid.UUID] = Field(default=None, description="Alias legacy de proposal_id")
    doi: Optional[str] = Field(default=None, description="DOI registrado si existe")
    title: Optional[str] = Field(default=None, max_length=1000, description="Título del documento")
    alternative_titles: List[str] = Field(default_factory=list, max_length=20, description="Títulos alternativos (ej. dc.title.alternative)")
    author: Optional[str] = Field(default=None, description="Primer autor")
    year: Optional[int] = Field(default=None, description="Año de publicación")
    excluded_dois: List[str] = Field(default_factory=list, max_length=200, description="DOIs rechazados previamente")
    excluded_titles: List[str] = Field(default_factory=list, max_length=200, description="Títulos candidatos rechazados previamente")
    excluded_sources: List[str] = Field(default_factory=list, max_length=20, description="Fuentes rechazadas previamente")

    @property
    def resolved_proposal_id(self) -> uuid.UUID:
        val = self.proposal_id or self.item_id
        if not val:
            raise ValueError("Debe proporcionar proposal_id o item_id")
        return val


class CandidateMetadataDTO(BaseModel):
    title: str
    authors: List[str] = []
    doi: Optional[str] = Field(default=None, max_length=512)
    year: Optional[int] = None
    source: str
    url: Optional[str] = None
    abstract: Optional[str] = Field(default=None, max_length=50000)
    keywords: Optional[List[str]] = None
    author_keywords: Optional[List[str]] = None
    automated_concepts: Optional[List[str]] = None
    funding_source: Optional[List[str]] = None
    funding_agency: Optional[str] = None
    funding_id: Optional[str] = None
    funding_grant_number: Optional[str] = None
    funders: List[Dict[str, Optional[str]]] = Field(default_factory=list)
    oa_status: Optional[str] = None
    license: Optional[str] = None
    version_type: Optional[str] = None


class RetrievalResponse(BaseModel):
    outcome: str
    max_score: float
    best_source: Optional[str] = None
    consolidated: Dict[str, Any]
    query_statuses: Dict[str, str]
    query_attempts: Dict[str, int] = Field(default_factory=dict)

