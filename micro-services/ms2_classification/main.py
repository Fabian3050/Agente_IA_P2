import sys
import os

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
if CURRENT_DIR not in sys.path:
    sys.path.insert(0, CURRENT_DIR)

COMMON_DIR = os.path.abspath(os.path.join(CURRENT_DIR, "..", "common"))
if os.path.exists(COMMON_DIR) and COMMON_DIR not in sys.path:
    sys.path.insert(0, os.path.abspath(os.path.join(CURRENT_DIR, "..")))

from fastapi import FastAPI, Depends, HTTPException, Query
from common.http_security import configure_http_security
from sqlalchemy.orm import Session

from common.route_authorization import validate_route_authorization
from common.service_auth import InternalServiceAuth, validate_service_configuration
from common.db_permissions import grant_ms4_table_access
from common.database import get_db, Base, engine, init_schemas
from models import ClassificationRequest, ClassificationResultResponse, Category
from services.classification_service import MS2ClassificationWorker
from api.classification_router import router as classification_router
from api.ollama_router import router as ollama_router

app = FastAPI(
    title="MS2: Clasificación Área OCDE / ODS",
    description="Microservicio 2 - Inferencia semántica con LLM local Ollama, modelos estructurados Pydantic y bitácora de inferencia.",
    version="3.0.0", redirect_slashes=False, docs_url=None, redoc_url=None, openapi_url=None
)

app.add_middleware(InternalServiceAuth, service="ms2")
configure_http_security(app)

worker = MS2ClassificationWorker()

# Registrar routers trasladados desde app/
app.include_router(classification_router)
app.include_router(ollama_router)


@app.on_event("startup")
def startup():
    validate_route_authorization(app, "ms2")
    validate_service_configuration("ms2")
    init_schemas(engine)
    Base.metadata.create_all(bind=engine)
    if engine.dialect.name == "postgresql" and os.getenv("SERVICE_ID"):
        with engine.begin() as conn:
            grant_ms4_table_access(conn, "ms2_classification")


@app.get("/health")
def health():
    return {"service": "ms2_classification", "status": "healthy", "port": 8002}


@app.get("/model-info")
async def get_model_info():
    """Retorna el modelo LLM real configurado en MS2 y los modelos detectados en Ollama."""
    import httpx
    from services.classification_service import MODEL_VERSION

    ollama_base = os.getenv("OLLAMA_BASE_URL", "http://ollama:11434").rstrip("/")
    installed_models = []
    for base in [ollama_base, "http://ollama:11434", "http://host.docker.internal:11434", "http://localhost:11434"]:
        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                r = await client.get(f"{base.rstrip('/')}/api/tags")
                if r.status_code == 200:
                    data = r.json()
                    installed_models = [m.get("name") for m in data.get("models", []) if m.get("name")]
                    break
        except Exception:
            continue

    return {
        "active_model": MODEL_VERSION,
        "provider": "Ollama",
        "installed_models": installed_models
    }


@app.get("/categories")
def list_categories(scheme: str = Query("OCDE", pattern="^(OCDE|ODS)$")):
    """Complete controlled catalog, including categories never selected by the LLM."""
    from services.ocde_service import get_ocde_areas
    from services.ods_service import get_ods_areas
    if scheme == "OCDE":
        rows = {r["id_disciplina"]: r["nombre_disciplina"] for r in get_ocde_areas()
                if r["id_disciplina"] and r["nombre_disciplina"]}
    else:
        rows = {r["codigo"]: r["area"] for r in get_ods_areas() if r["codigo"]}
    return [{"code": code, "name": name, "scheme": scheme} for code, name in rows.items()]


@app.post("/classify", response_model=ClassificationResultResponse)
async def classify_publication(payload: ClassificationRequest, db: Session = Depends(get_db)):
    """
    Ejecuta la inferencia semántica con Llama 3.2 (3B) en Ollama a T=0.0.
    Escribe exclusivamente en LLM_Classification_Log y Category.
    """
    try:
        result = await worker.execute_classification(
            item_id=payload.item_id,
            title=payload.title,
            abstract=payload.abstract,
            keywords=payload.keywords,
            db=db if payload.persist else None,
            temperature=payload.temperature,
            repetition_number=payload.repetition_number
        )
        return result
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error en clasificación MS2: {str(e)}")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8002, reload=True)
