import uuid
from typing import Any, Callable, Dict, Optional

from fastapi import HTTPException, Security, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from common.session_jwt import (
    JWTConfigurationError, JWTValidationError, issue_session_token, verify_session_token,
)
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
    if not role_name:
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


def require_roles(*allowed_roles: str) -> Callable[[Dict[str, Any]], Dict[str, Any]]:
    normalized_allowed = {nr for r in allowed_roles if (nr := normalize_role(r)) is not None}

    def _checker(claims: Dict[str, Any] = Security(get_current_claims)) -> Dict[str, Any]:
        user_role = claims.get("normalized_role")
        if user_role is None:
            user_role = normalize_role(claims.get("role"))
        if user_role and user_role in normalized_allowed:
            return claims
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Acceso denegado para el rol '{claims.get('role')}'. Se requiere: {sorted(normalized_allowed)}",
        )

    return _checker


require_admin = require_roles("Admin")
require_curator_or_admin = require_roles("Admin", "Curador_VRIIC")
require_any_authenticated = require_roles("Admin", "Curador_VRIIC", "Academico")
