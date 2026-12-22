"""SEG-07: directional, service-specific credentials, not user session JWTs."""
import hmac
import os
from starlette.responses import JSONResponse
from fastapi import Request, HTTPException
from starlette.routing import compile_path
from common.route_authorization import INTERNAL, ROUTE_POLICIES

EDGES = {("ms4", "ms1"), ("ms4", "ms2"), ("ms4", "ms3"), ("ms1", "ms3")}

def edge_key(source, target):
    if (source, target) not in EDGES:
        raise RuntimeError("Unauthorized service relationship")
    key = os.environ.get(f"SERVICE_KEY_{source.upper()}_{target.upper()}", "")
    if len(key) < 43 or len(set(key)) < 16 or not key.isascii():
        raise RuntimeError("Missing or invalid service credential")
    return key

def service_headers(target):
    source = os.environ.get("SERVICE_ID", "")
    return {"X-Service-Id": source, "X-Service-Authorization": edge_key(source, target)}

def validate_service_configuration(service):
    for source, target in EDGES:
        if service in (source, target):
            edge_key(source, target)
    if os.environ.get("SERVICE_ID") != service:
        raise RuntimeError("Incorrect SERVICE_ID")

def allowed_service(source, target, method, path):
    if (source, target) not in EDGES:
        return False
    if target == "ms3" and source == "ms1":
        return method == "POST" and path == "/auth/introspect"
    return True

def verify_service_request(request: Request, target: str, allowed_sources: frozenset):
    source_values = request.headers.getlist("x-service-id")
    key_values = request.headers.getlist("x-service-authorization")
    source = source_values[0] if len(source_values) == 1 else ""
    valid = source in allowed_sources and allowed_service(source, target, request.method, request.url.path)
    try:
        valid = valid and len(key_values) == 1 and hmac.compare_digest(key_values[0].encode(), edge_key(source, target).encode())
    except RuntimeError:
        valid = False
    if not valid:
        raise HTTPException(401, "Acceso interno no autorizado")
    return source

def require_ms4_audit_writer(request: Request):
    # Only authenticated MS4 may submit durable events with the actor it derived from a session.
    return verify_service_request(request, "ms3", frozenset({"ms4"}))

def require_introspection_client(request: Request):
    return verify_service_request(request, "ms3", frozenset({"ms4", "ms1"}))

class InternalServiceAuth:
    def __init__(self, app, service):
        self.app = app
        self.service = service
        self.routes = [(method, compile_path(path)[0]) for (method, path), policy
                       in ROUTE_POLICIES[service].items() if policy == INTERNAL]

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and any(m == scope["method"] and r.fullmatch(scope["path"]) for m, r in self.routes):
            headers = {}
            for k, v in scope["headers"]:
                headers.setdefault(k.lower(), []).append(v)
            ids = headers.get(b"x-service-id", [])
            keys = headers.get(b"x-service-authorization", [])
            source = ids[0].decode("ascii", errors="replace") if len(ids) == 1 else ""
            permitted = allowed_service(source, self.service, scope["method"], scope["path"])
            try:
                valid = permitted and len(keys) == 1 and hmac.compare_digest(keys[0], edge_key(source, self.service).encode())
            except RuntimeError:
                valid = False
            if not valid:
                await JSONResponse({"detail": "Acceso interno no autorizado"}, status_code=401)(scope, receive, send)
                return
        await self.app(scope, receive, send)
