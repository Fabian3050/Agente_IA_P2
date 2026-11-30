import sys
import os

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
if CURRENT_DIR not in sys.path:
    sys.path.insert(0, CURRENT_DIR)

COMMON_DIR = os.path.abspath(os.path.join(CURRENT_DIR, "..", "common"))
if os.path.exists(COMMON_DIR) and COMMON_DIR not in sys.path:
    sys.path.insert(0, os.path.abspath(os.path.join(CURRENT_DIR, "..")))

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text
from common.database import Base, engine, SessionLocal
from api.audit_router import router as audit_router
from api.auth_router import router as auth_router
from services.seed_service import seed_roles, seed_initial_users

app = FastAPI(
    title="MS3: Gestión de Usuarios, RBAC y Auditoría Inmutable",
    description="Microservicio 3 - Autenticación institucional OpenID Connect / OAuth 2.0, verificación de roles RBAC y bitácora INSERT-only.",
    version="3.0.0"
)

# Configurar middleware CORS para permitir solicitudes desde el frontend (Vite / Docker / SPA)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(audit_router)
app.include_router(auth_router)


@app.on_event("startup")
def startup():
    Base.metadata.create_all(bind=engine)

    # Migración idempotente para asegurar columnas OIDC en tabla 'user' y flexibilidad en 'audit_log'
    try:
        with engine.connect() as conn:
            conn.execute(text('ALTER TABLE "user" ADD COLUMN IF NOT EXISTS sub VARCHAR(255);'))
            conn.execute(text('ALTER TABLE "user" ADD COLUMN IF NOT EXISTS last_login TIMESTAMP;'))
            conn.execute(text('ALTER TABLE "user" ADD COLUMN IF NOT EXISTS approval_status VARCHAR(30) DEFAULT \'APPROVED\' NOT NULL;'))
            conn.execute(text('ALTER TABLE "user" ADD COLUMN IF NOT EXISTS created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP;'))
            conn.execute(text('CREATE UNIQUE INDEX IF NOT EXISTS ix_user_sub ON "user" (sub);'))
            # Migración defensiva para audit_log: permitir NULL en id_item_enrichment y DROP FK constraint si existiera
            conn.execute(text('ALTER TABLE "audit_log" ALTER COLUMN id_item_enrichment DROP NOT NULL;'))
            conn.execute(text('ALTER TABLE "audit_log" DROP CONSTRAINT IF EXISTS audit_log_id_item_enrichment_fkey;'))
            conn.execute(text('ALTER TABLE "audit_log" ALTER COLUMN id_item_enrichment TYPE VARCHAR(100) USING id_item_enrichment::varchar;'))
            conn.commit()
    except Exception as e:
        print(f"[MS3] Esquema 'user' / 'audit_log' actualizado / advertencia: {e}")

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
