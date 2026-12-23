"""Perfil único para los JWT de sesión internos emitidos por MS3."""
import hashlib
import os
import time
import uuid
from typing import Any, Dict, Optional, Tuple

import jwt

ALGORITHM = "HS256"
ISSUER = "agente-ia-ms3-auth"
AUDIENCE = "agente-ia-api"
TOKEN_TYPE = "agente-ia-session+jwt"
REQUIRED_CLAIMS = ("sub", "iss", "aud", "iat", "nbf", "exp", "jti", "token_use")
# Huella de la antigua clave pública de desarrollo: nunca debe aceptarse.
_LEGACY_KEY_SHA256 = "82580ad5ac29dc580f39729a996f5a06b980292e8fdc3170d2182b1f895b5d4b"


class JWTConfigurationError(RuntimeError):
    """La configuración local no permite emitir ni validar sesiones."""


class JWTValidationError(ValueError):
    """El token no cumple el perfil de sesión interna."""


def get_jwt_settings() -> Tuple[str, int]:
    secret = os.getenv("JWT_SECRET_KEY", "")
    if (
        len(secret.encode("utf-8")) < 32
        or not secret.strip()
        or len(set(secret)) < 8
        or hashlib.sha256(secret.encode("utf-8")).hexdigest() == _LEGACY_KEY_SHA256
    ):
        raise JWTConfigurationError(
            "JWT_SECRET_KEY requiere una clave aleatoria propia de al menos 32 bytes."
        )
    if os.getenv("JWT_ALGORITHM", ALGORITHM) != ALGORITHM:
        raise JWTConfigurationError("JWT_ALGORITHM debe ser HS256.")
    try:
        minutes = int(os.getenv("JWT_EXPIRATION_MINUTES", "60"))
    except ValueError as exc:
        raise JWTConfigurationError("JWT_EXPIRATION_MINUTES debe ser un entero.") from exc
    if not 1 <= minutes <= 1440:
        raise JWTConfigurationError("JWT_EXPIRATION_MINUTES debe estar entre 1 y 1440.")
    return secret, minutes * 60


def validate_jwt_configuration() -> None:
    """Falla antes de atender solicitudes si falta una configuración segura."""
    get_jwt_settings()


def _is_uuid(value: Any) -> bool:
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value
    except (ValueError, AttributeError, TypeError):
        return False


def issue_session_token(
    identity: Dict[str, Any], expires_in: Optional[int] = None
) -> Tuple[str, int]:
    secret, max_lifetime = get_jwt_settings()
    lifetime = max_lifetime if expires_in is None else expires_in
    if type(lifetime) is not int or not 0 < lifetime <= max_lifetime:
        raise JWTValidationError("Duración de sesión inválida.")
    if not _is_uuid(identity.get("sub")):
        raise JWTValidationError("Identificador de sesión inválido.")

    now = int(time.time())
    claims = {
        name: identity[name]
        for name in ("sub", "email", "name", "role", "orcid", "dspace_person_id")
        if name in identity
    }
    claims.update(
        iss=ISSUER, aud=AUDIENCE, iat=now, nbf=now, exp=now + lifetime,
        jti=str(uuid.uuid4()), token_use="session",
    )
    token = jwt.encode(claims, secret, algorithm=ALGORITHM, headers={"typ": TOKEN_TYPE})
    return token, lifetime


def verify_session_token(token: str) -> Dict[str, Any]:
    secret, max_lifetime = get_jwt_settings()
    try:
        header = jwt.get_unverified_header(token)
        if header.get("alg") != ALGORITHM or header.get("typ") != TOKEN_TYPE:
            raise JWTValidationError("Tipo o algoritmo de sesión inválido.")
        claims = jwt.decode(
            token,
            secret,
            algorithms=[ALGORITHM],
            issuer=ISSUER,
            audience=AUDIENCE,
            options={"require": list(REQUIRED_CLAIMS), "strict_aud": True},
        )
        if (
            claims["token_use"] != "session"
            or not _is_uuid(claims["sub"])
            or not _is_uuid(claims["jti"])
            or any(type(claims[name]) is not int for name in ("iat", "nbf", "exp"))
        ):
            raise JWTValidationError("Claims de sesión inválidos.")

        now = int(time.time())
        if not (
            claims["iat"] <= claims["nbf"] <= now < claims["exp"]
            and claims["exp"] - claims["iat"] <= max_lifetime
        ):
            raise JWTValidationError("Vigencia de sesión inválida.")
        return claims
    except (jwt.PyJWTError, TypeError, ValueError, OverflowError) as exc:
        raise JWTValidationError("Token de sesión inválido o expirado.") from exc
