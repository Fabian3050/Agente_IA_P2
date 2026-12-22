import base64
import hashlib
import hmac
import json
import os
import time
import uuid
from typing import Any, Callable, Dict, Optional

from fastapi import HTTPException, Security, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

JWT_SECRET_KEY = os.getenv("JWT_SECRET_KEY", "agente-ia-vriic-usach-jwt-secret-key-2026-v3")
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


def _b64url_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding)


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def verify_jwt_token(token: str) -> Dict[str, Any]:
    parts = token.strip().split(".")
    if len(parts) != 3:
        raise ValueError("Token JWT malformado")
    h_b64, p_b64, sig_b64 = parts
    signing_input = f"{h_b64}.{p_b64}".encode("utf-8")
    expected_sig = hmac.new(JWT_SECRET_KEY.encode("utf-8"), signing_input, hashlib.sha256).digest()
    provided_sig = _b64url_decode(sig_b64)
    if not hmac.compare_digest(expected_sig, provided_sig):
        raise ValueError("Firma del token JWT inválida")
    claims = json.loads(_b64url_decode(p_b64).decode("utf-8"))
    exp = claims.get("exp")
    if exp and int(time.time()) > int(exp):
        raise ValueError("Token JWT expirado")
    return claims


def create_signed_jwt(
    role: Optional[str] = "Admin",
    user_id: Optional[str] = None,
    orcid: Optional[str] = None,
    email: str = "test@usach.cl",
    name: str = "Usuario Test",
    expires_in: int = 3600,
) -> str:
    now = int(time.time())
    header = {"alg": "HS256", "typ": "JWT"}
    resolved_role = normalize_role(role) or role
    payload = {
        "sub": user_id or str(uuid.uuid4()),
        "email": email,
        "name": name,
        "role": resolved_role,
        "orcid": orcid,
        "iss": "agente-ia-ms3-auth",
        "iat": now,
        "exp": now + expires_in,
    }
    h_b64 = _b64url_encode(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    p_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{h_b64}.{p_b64}".encode("utf-8")
    sig_b64 = _b64url_encode(hmac.new(JWT_SECRET_KEY.encode("utf-8"), signing_input, hashlib.sha256).digest())
    return f"{h_b64}.{p_b64}.{sig_b64}"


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
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Token inválido o expirado: {exc}",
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
