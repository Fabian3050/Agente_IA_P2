import os
import sys
import uuid
from datetime import datetime
from typing import Optional, Dict, Any, Union
from sqlalchemy import Column, String, Boolean, JSON, Text, DateTime, ForeignKey, CheckConstraint, Uuid
from sqlalchemy.orm import relationship
from pydantic import BaseModel, Field, field_validator

try:
    from common.database import Base
except ImportError:
    _micro_services_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    if _micro_services_dir not in sys.path:
        sys.path.insert(0, _micro_services_dir)
    from common.database import Base


class Role(Base):
    __tablename__ = "role"
    __table_args__ = {"schema": "ms3_auth", "extend_existing": True}

    id = Column(Uuid, primary_key=True, default=uuid.uuid4)
    name = Column(String(50), unique=True, nullable=False)
    description = Column(String(255), nullable=True)

    users = relationship(lambda: User, back_populates="role", overlaps="role,users")


class User(Base):
    __tablename__ = "user"
    __table_args__ = {"schema": "ms3_auth", "extend_existing": True}

    id = Column(Uuid, primary_key=True, default=uuid.uuid4)
    id_role = Column(Uuid, ForeignKey("ms3_auth.role.id"), nullable=False, index=True)
    name = Column(String(100), nullable=False)
    last_name = Column(String(100), nullable=False)
    email = Column(String(255), unique=True, nullable=False, index=True)
    sub = Column(String(255), unique=True, nullable=True, index=True)
    orcid = Column(String(50), nullable=True)
    dspace_person_id = Column(String(100), nullable=True)
    is_active = Column(Boolean, default=True, nullable=False)
    approval_status = Column(String(30), default="APPROVED", nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    last_login = Column(DateTime, nullable=True)

    role = relationship(lambda: Role, back_populates="users", overlaps="role,users")
    audit_logs = relationship(lambda: AuditLog, back_populates="user", overlaps="audit_logs,user")


class AuthSession(Base):
    __tablename__ = "auth_session"
    __table_args__ = {"schema": "ms3_auth", "extend_existing": True}

    jti = Column(Uuid, primary_key=True)
    user_id = Column(Uuid, ForeignKey("ms3_auth.user.id"), nullable=False, index=True)
    expires_at = Column(DateTime, nullable=False, index=True)
    revoked_at = Column(DateTime, nullable=True)


class AuditLog(Base):
    __tablename__ = "audit_log"
    __table_args__ = (
        CheckConstraint(
            "action IN ('Abrir', 'Aprobar', 'Rechazar', 'Editar', 'Validar', 'Invalidar', "
            "'Exportar', 'Inicio de sesión', 'Cierre de sesión', 'Monitoreo de registros', 'Crear Usuario', "
            "'Modificar Usuario', 'Aprobar Solicitud de Acceso', 'Rechazar Solicitud de Acceso', 'Modificar Estado Usuario', "
            "'Campaña Anual Programada', 'Campaña Anual Manual', 'Reencolar', 'Cargar', 'Cerrar', 'Solicitud de Acceso', 'Enriquecimiento IA')",
            name="ck_audit_log_action",
        ),
        {"schema": "ms3_auth", "extend_existing": True},
    )

    id = Column(Uuid, primary_key=True, default=uuid.uuid4)
    id_user = Column(Uuid, ForeignKey("ms3_auth.user.id"), nullable=False, index=True)
    # Referencias lógicas a ms4_orchestrator (FKs físicas en schema_v4.sql)
    id_proposal = Column(Uuid, nullable=True, index=True)
    id_field_proposal = Column(Uuid, nullable=True, index=True)
    event_id = Column(Uuid, unique=True, nullable=True, index=True)
    action = Column(String(50), nullable=False, index=True)
    previous_value = Column(JSON, nullable=True)
    new_value = Column(JSON, nullable=True)
    rejection_reason = Column(Text, nullable=True)
    timestamp = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)

    user = relationship(lambda: User, back_populates="audit_logs", overlaps="audit_logs,user")


class AuditLogCreateRequest(BaseModel):
    user_id: Optional[Union[uuid.UUID, str]] = None
    proposal_id: Optional[Union[uuid.UUID, str]] = None
    field_proposal_id: Optional[Union[uuid.UUID, str]] = None
    event_id: Optional[Union[uuid.UUID, str]] = None
    item_id: Optional[Union[uuid.UUID, str]] = None
    action: str = Field(description="Acción auditable ('Abrir', 'Aprobar', 'Rechazar', 'Editar', etc.)")
    previous_value: Optional[Dict[str, Any]] = None
    new_value: Optional[Dict[str, Any]] = None
    rejection_reason: Optional[str] = Field(default=None, max_length=4000)


class AuditLogDTO(BaseModel):
    id: uuid.UUID
    user_id: Optional[Union[uuid.UUID, str]] = None
    proposal_id: Optional[uuid.UUID] = None
    field_proposal_id: Optional[uuid.UUID] = None
    action: str
    previous_value: Optional[Dict[str, Any]] = None
    new_value: Optional[Dict[str, Any]] = None
    rejection_reason: Optional[str] = Field(default=None, max_length=4000)
    timestamp: datetime


class UserDTO(BaseModel):
    id: uuid.UUID
    name: str
    last_name: str
    email: str
    role_name: str
    sub: Optional[str] = None
    orcid: Optional[str] = Field(default=None, max_length=50)
    dspace_person_id: Optional[str] = Field(default=None, max_length=100)
    is_active: bool
    approval_status: Optional[str] = "APPROVED"
    last_login: Optional[datetime] = None


class TokenResponseDTO(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    user: UserDTO


class OIDCCallbackRequest(BaseModel):
    code: str
    state: Optional[str] = Field(default=None, max_length=512)
    redirect_uri: Optional[str] = None


class OIDCTokenExchangeRequest(BaseModel):
    id_token: str = Field(description="JWT ID Token emitido por el proveedor OIDC institucional")


class MockLoginRequest(BaseModel):
    email: str
    role_name: str = "Curador_VRIIC"
    name: str = "Usuario"
    last_name: str = "Institucional"
    orcid: Optional[str] = Field(default=None, max_length=50)
    dspace_person_id: Optional[str] = Field(default=None, max_length=100)

    @field_validator("email")
    @classmethod
    def validate_institutional_email(cls, v: str) -> str:
        clean = v.strip().lower()
        if not clean.endswith("@usach.cl"):
            raise ValueError(f"Acceso denegado: El correo '{clean}' no pertenece al dominio institucional (@usach.cl).")
        return clean


class CreateUserRequest(BaseModel):
    email: str = Field(description="Correo electrónico institucional")
    name: str = Field(description="Nombres")
    last_name: str = Field(description="Apellidos")
    role_name: str = Field(default="Curador_VRIIC", description="'Admin', 'Curador_VRIIC' o 'Academico'")
    orcid: Optional[str] = Field(default=None, description="Identificador persistente ORCID")
    dspace_person_id: Optional[str] = Field(default=None, description="UUID del perfil de persona en DSpace-CRIS")
    sub: Optional[str] = Field(default=None, description="Subject OIDC del proveedor institucional")
    is_active: bool = Field(default=True, description="Estado de activación del usuario")

    @field_validator("email")
    @classmethod
    def validate_institutional_email(cls, v: str) -> str:
        clean = v.strip().lower()
        if not clean.endswith("@usach.cl"):
            raise ValueError(f"Acceso denegado: El correo '{clean}' debe pertenecer al dominio institucional (@usach.cl).")
        return clean


class UpdateUserRequest(BaseModel):
    name: Optional[str] = Field(default=None, max_length=100)
    last_name: Optional[str] = Field(default=None, max_length=100)
    role_name: Optional[str] = None
    orcid: Optional[str] = Field(default=None, max_length=50)
    dspace_person_id: Optional[str] = Field(default=None, max_length=100)
    is_active: Optional[bool] = None
    admin_user_id: Optional[str] = None


class ApproveUserRequest(BaseModel):
    role_name: Optional[str] = Field(default=None, description="Rol a asignar al aprobar ('Academico', 'Curador_VRIIC', 'Admin')")
    admin_user_id: Optional[str] = None


class TokenIntrospectRequest(BaseModel):
    token: str = Field(min_length=1, max_length=16384)


class TokenIntrospectResponse(BaseModel):
    active: bool
    user_id: Optional[str] = None
    email: Optional[str] = None
    name: Optional[str] = Field(default=None, max_length=100)
    role: Optional[str] = None
    orcid: Optional[str] = Field(default=None, max_length=50)
    dspace_person_id: Optional[str] = Field(default=None, max_length=100)
    exp: Optional[int] = None