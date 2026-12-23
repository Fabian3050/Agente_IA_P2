import uuid
from typing import Any, Callable, Dict, Optional

from fastapi import HTTPException, Security, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from common.session_jwt import (
    JWTConfigurationError, JWTValidationError, issue_session_token, verify_session_token,
)
from common.route_authorization import mark_role_dependency

http_bearer_scheme = HTTPBearer(auto_error=False)

ROLE_ALIASES = {
    "admin": "Admin",
    "administrador": "Admin",
    "curador": "Curador_VRIIC",
    "curador_vriic": "Curador_VRIIC",
    "academico": "Academico",
    "académico": "Academico",
}


def normalize_role(role_name: Optional[str]) -> Optional[str]:
    if not isinstance(role_name, str) or not role_name.strip():
        return None
    return ROLE_ALIASES.get(str(role_name).strip().lower())


def verify_jwt_token(token: str) -> Dict[str, Any]:
    return verify_session_token(token)


def create_signed_jwt(
    role: Optional[str] = "Admin",
    user_id: Optional[str] = None,
    orcid: Optional[str] = None,
    email: str = "test@usach.cl",
    name: str = "Usuario Test",
    expires_in: int = 3600,
) -> str:
    # Compatibilidad con los fixtures de las pruebas de autorización.
    token, _ = issue_session_token({
        "sub": user_id or str(uuid.uuid4()),
        "email": email,
        "name": name,
        "role": normalize_role(role) or role,
        "orcid": orcid,
    }, expires_in=expires_in)
    return token


def get_current_claims(
    credentials: Optional[HTTPAuthorizationCredentials] = Security(http_bearer_scheme),
) -> Dict[str, Any]:
    if not credentials or not credentials.credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Credenciales de autenticación no proporcionadas (Bearer token requerido)",
            headers={"WWW-Authenticate": "Bearer"},
        )
    try:
        claims = verify_jwt_token(credentials.credentials)
    except JWTConfigurationError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Autenticación no disponible",
        )
    except JWTValidationError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token inválido o expirado",
            headers={"WWW-Authenticate": "Bearer"},
        )
    claims["normalized_role"] = normalize_role(claims.get("role"))
    return claims


def get_active_claims(
    credentials: Optional[HTTPAuthorizationCredentials] = Security(http_bearer_scheme),
) -> Dict[str, Any]:
    claims = get_current_claims(credentials)
    from common.session_introspection import check_active_session
    check_active_session(credentials.credentials, claims)
    return claims


def normalize_allowed_roles(*roles: str):
    """Rechaza políticas mal configuradas en lugar de omitir roles."""
    normalized = frozenset(normalize_role(role) for role in roles)
    if not normalized or None in normalized:
        raise ValueError("La política RBAC debe especificar roles válidos.")
    return normalized


def ensure_role_allowed(role: Optional[str], allowed_roles) -> None:
    if normalize_role(role) not in allowed_roles:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Acceso denegado: rol sin permisos para esta operación",
        )


def require_roles(*allowed_roles: str) -> Callable[[Dict[str, Any]], Dict[str, Any]]:
    normalized_allowed = normalize_allowed_roles(*allowed_roles)

    def _checker(claims: Dict[str, Any] = Security(get_active_claims)) -> Dict[str, Any]:
        # El rol procede exclusivamente del JWT verificado.
        ensure_role_allowed(claims.get("role"), normalized_allowed)
        return claims

    return mark_role_dependency(_checker, normalized_allowed)


require_admin = require_roles("Admin")
require_curator_or_admin = require_roles("Admin", "Curador_VRIIC")
require_any_authenticated = require_roles("Admin", "Curador_VRIIC", "Academico")
