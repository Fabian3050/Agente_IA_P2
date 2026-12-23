import os
import sys
import uuid
from datetime import datetime
from typing import Optional, List
from pydantic import BaseModel, Field
from sqlalchemy import (
    Column, Integer, String, Text, Float, Boolean, JSON,
    DateTime, CheckConstraint, UniqueConstraint, Uuid
)

try:
    from common.database import Base
except ImportError:
    _micro_services_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    if _micro_services_dir not in sys.path:
        sys.path.insert(0, _micro_services_dir)
    from common.database import Base


class Category(Base):
    __tablename__ = "category"
    __table_args__ = (
        UniqueConstraint("scheme", "code", name="uq_category_scheme_code"),
        CheckConstraint("scheme IN ('OCDE', 'ODS')", name="ck_category_scheme"),
        {"schema": "ms2_classification", "extend_existing": True},
    )

    id = Column(Uuid, primary_key=True, default=uuid.uuid4)
    code = Column(String(50), nullable=False, index=True)
    name = Column(String(255), nullable=False)
    scheme = Column(String(20), nullable=False, index=True)
    version = Column(String(20), nullable=False)
    description = Column(Text, nullable=True)


class LLMClassificationLog(Base):
    __tablename__ = "llm_classification_log"
    __table_args__ = (
        CheckConstraint("classification_type IN ('OCDE', 'ODS')", name="ck_llm_classification_type"),
        {"schema": "ms2_classification", "extend_existing": True},
    )

    id = Column(Uuid, primary_key=True, default=uuid.uuid4)
    # Referencia lógica a ms4_orchestrator.enrichment_proposal.id (FK física en schema_v4.sql)
    id_proposal = Column(Uuid, nullable=False, index=True)
    classification_type = Column(String(20), nullable=False, index=True)
    model_version = Column(String(100), nullable=False)
    prompt_template_version = Column(String(50), nullable=False)
    prompt = Column(Text, nullable=False)
    temperature = Column(Float, default=0.3, nullable=False)
    seed = Column(Integer, nullable=True)
    repetition_number = Column(Integer, default=1, nullable=False)
    result_json = Column(JSON, nullable=True)
    llm_reasoning = Column(Text, nullable=True)
    is_info_sufficient = Column(Boolean, default=True, nullable=False)
    execution_time_ms = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


# =============================================================================
# ESQUEMAS PYDANTIC (DTOs)
# =============================================================================

class ClassificationRequest(BaseModel):
    item_id: uuid.UUID = Field(description="UUID de la propuesta o item en MS4")
    title: Optional[str] = Field(default=None)
    abstract: Optional[str] = Field(default=None)
    keywords: Optional[str] = Field(default=None)
    temperature: float = Field(default=0.0)
    repetition_number: int = Field(default=1)
    persist: bool = Field(default=True, description="Si es False, ejecuta la inferencia sin guardar logs en BD")


class OCDEItemDTO(BaseModel):
    codigo_area: str
    nombre_area: str
    codigo_subarea: str = ""
    nombre_subarea: str = ""
    codigo_disciplina: str
    nombre_disciplina: str
    justificacion: str
    confidence_score: Optional[float] = None


class ODSItemDTO(BaseModel):
    numero_ods: str
    nombre_ods: str
    justificacion: str
    confidence_score: Optional[float] = None


class ClassificationResultResponse(BaseModel):
    is_info_sufficient: bool
    ocde_categories: List[OCDEItemDTO]
    ods_categories: List[ODSItemDTO]
    ocde_reasoning: Optional[str] = None
    ods_reasoning: Optional[str] = None
    execution_time_total_ms: int
    area_ocde: Optional[List[str]] = None
    area_ods: Optional[List[str]] = None