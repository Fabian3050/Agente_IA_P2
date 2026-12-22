"""Validate online at MS3 for every authenticated business operation."""
import os
import httpx
from fastapi import HTTPException

def check_active_session(token, claims):
    from common.service_auth import service_headers
    url = os.environ.get("MS3_AUTH_URL", "http://localhost:8003").rstrip("/") + "/auth/introspect"
    try:
        with httpx.Client(timeout=5.0, follow_redirects=False, trust_env=False) as client:
            reply = client.post(url, json={"token": token}, headers=service_headers("ms3"))
            reply.raise_for_status()
            result = reply.json()
        if not isinstance(result, dict):
            raise ValueError("Invalid introspection response")
    except (httpx.HTTPError, ValueError, RuntimeError):
        raise HTTPException(503, "Servicio de autenticación no disponible")
    if result.get("active") is not True or result.get("user_id") != claims["sub"] or result.get("role") != claims.get("role") or result.get("exp") != claims["exp"]:
        raise HTTPException(401, "Sesión inválida o revocada", headers={"WWW-Authenticate": "Bearer"})
