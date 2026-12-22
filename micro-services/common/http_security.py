"""Restrict browser origins, reject oversized requests and hide internals."""
import os
from urllib.parse import urlsplit
from fastapi import Request, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.base import BaseHTTPMiddleware

def origins():
    values = [v.strip() for v in os.getenv("CORS_ALLOWED_ORIGINS", "").split(",") if v.strip()]
    for v in values:
        u = urlsplit(v)
        if u.scheme not in ("http", "https") or not u.hostname or u.path or u.query or u.fragment or u.username or "*" in v:
            raise RuntimeError("Invalid CORS origin")
        if os.getenv("APP_ENV", "production") == "production" and u.scheme != "https":
            raise RuntimeError("Production CORS origins must use HTTPS")
    return values

class BodyLimit:
    def __init__(self, app, max_bytes=16*1024*1024):
        self.app, self.max_bytes = app, max_bytes
    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        if scope["method"] not in ("POST", "PUT", "PATCH", "DELETE"):
            return await self.app(scope, receive, send)
        data = bytearray()
        while True:
            msg = await receive()
            if msg["type"] == "http.disconnect":
                return
            data.extend(msg.get("body", b""))
            if len(data) > self.max_bytes:
                return await JSONResponse({"detail": "Solicitud demasiado grande"}, status_code=413)(scope, receive, send)
            if not msg.get("more_body"):
                break
        delivered = False
        async def replay():
            nonlocal delivered
            if delivered:
                return await receive()
            delivered = True
            return {"type": "http.request", "body": bytes(data), "more_body": False}
        await self.app(scope, replay, send)

def configure_http_security(app):
    app.add_middleware(BodyLimit)
    app.add_middleware(CORSMiddleware, allow_origins=origins(),
        allow_credentials=True, allow_methods=["GET","POST","PATCH","DELETE","OPTIONS"],
        allow_headers=["Authorization","Content-Type"])
    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        return JSONResponse({"detail": "Datos de solicitud inválidos"}, status_code=422)
    @app.exception_handler(HTTPException)
    async def http_error(request, exc):
        detail = exc.detail if exc.status_code < 500 else "No se pudo completar la operación"
        return JSONResponse({"detail": detail}, status_code=exc.status_code, headers=exc.headers)
    @app.exception_handler(Exception)
    async def unhandled(request, exc):
        return JSONResponse({"detail": "Error interno del servicio"}, status_code=500)
