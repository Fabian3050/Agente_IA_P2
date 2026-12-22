import sys
import os

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
if CURRENT_DIR not in sys.path:
    sys.path.insert(0, CURRENT_DIR)

COMMON_DIR = os.path.abspath(os.path.join(CURRENT_DIR, "..", "common"))
if os.path.exists(COMMON_DIR) and COMMON_DIR not in sys.path:
    sys.path.insert(0, os.path.abspath(os.path.join(CURRENT_DIR, "..")))

from fastapi import FastAPI
from common.http_security import configure_http_security
from sqlalchemy import text
from common.session_jwt import validate_jwt_configuration
from common.route_authorization import validate_route_authorization
from common.service_auth import InternalServiceAuth, validate_service_configuration
from common.database import Base, engine, SessionLocal, init_schemas
from config import auth_config
from api.audit_router import router as audit_router
from api.auth_router import router as auth_router
from services.seed_service import seed_roles, seed_initial_users

app = FastAPI(
    title="MS3: Gestión de Usuarios, RBAC y Auditoría Inmutable",
    description="Microservicio 3 - Autenticación institucional OpenID Connect / OAuth 2.0, verificación de roles RBAC y bitácora INSERT-only.",
    version="3.0.0", redirect_slashes=False, docs_url=None, redoc_url=None, openapi_url=None
)

# Configurar middleware CORS para permitir solicitudes desde el frontend (Vite / Docker / SPA)
app.add_middleware(InternalServiceAuth, service="ms3")
configure_http_security(app)

app.include_router(audit_router)
app.include_router(auth_router)


@app.on_event("startup")
def startup():
    validate_route_authorization(app, "ms3")
    validate_service_configuration("ms3")
    validate_jwt_configuration()
    auth_config.validate_startup_security()
    init_schemas(engine)
    Base.metadata.create_all(bind=engine)


    try:
        db = SessionLocal()
        seed_roles(db)
        seed_initial_users(db)
        db.close()
    except Exception as e:
        print(f"[MS3] Advertencia sembrando usuarios/roles: {e}")


@app.get("/health")
def health():
    return {"service": "ms3_auth", "status": "healthy", "port": 8003}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8003, reload=True)
