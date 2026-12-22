"""Autorización de las operaciones de MS3 con rol institucional vigente."""
import uuid
from typing import Optional, Callable

from fastapi import Depends, HTTPException, Security, status
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.orm import Session

from common.database import get_db
from common.rbac import (
    ensure_role_allowed, get_current_claims, http_bearer_scheme,
    normalize_allowed_roles, normalize_role,
)
from common.route_authorization import mark_role_dependency
from models import User
from services.session_service import resolve_session


def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Security(http_bearer_scheme),
    db: Session = Depends(get_db),
) -> User:
    """Valida JWT, usuario y rol; no confía en un rol enviado por el cliente."""
    claims = get_current_claims(credentials)
    return resolve_session(db, claims)


def require_user_roles(*roles: str) -> Callable[[User], User]:
    """Comprueba los roles permitidos sobre el usuario resuelto por MS3."""
    allowed = normalize_allowed_roles(*roles)

    def role_checker(current_user: User = Depends(get_current_user)) -> User:
        ensure_role_allowed(current_user.role.name if current_user.role else None, allowed)
        return current_user

    return mark_role_dependency(role_checker, allowed)


def require_role(required_role: str) -> Callable[[User], User]:
    return require_user_roles(required_role)


require_admin = require_user_roles("Admin")
require_curator = require_user_roles("Admin", "Curador_VRIIC")
require_any_authenticated = require_user_roles("Admin", "Curador_VRIIC", "Academico")
