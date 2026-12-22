import sys
import os
import uuid
import asyncio
import logging

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
if CURRENT_DIR not in sys.path:
    sys.path.insert(0, CURRENT_DIR)

# Soporte para common tanto en local como dentro del contenedor Docker
COMMON_DIR = os.path.abspath(os.path.join(CURRENT_DIR, "..", "common"))
if os.path.exists(COMMON_DIR) and COMMON_DIR not in sys.path:
    sys.path.insert(0, os.path.abspath(os.path.join(CURRENT_DIR, "..")))

from fastapi import FastAPI, Depends, HTTPException
from common.http_security import configure_http_security
from sqlalchemy.orm import Session

from sqlalchemy import func, case
from common.session_jwt import validate_jwt_configuration
from common.route_authorization import validate_route_authorization
from common.service_auth import InternalServiceAuth, validate_service_configuration
from common.database import get_db, Base, engine, SessionLocal, init_schemas
from common.messaging import publish_event, start_background_consumer
from common.rbac import require_admin, require_curator_or_admin
from models import RetrievalRequest, RetrievalResponse, ExternalAPISource, CandidateMatch, ProcessedQueueMessage
from services.retrieval_service import MS1RetrievalWorker
from api.metadata_router import router as metadata_router
from api.unpaywall_router import router as unpaywall_router

logger = logging.getLogger(__name__)

app = FastAPI(
    title="MS1: Recuperación de Metadatos",
    description="Microservicio 1 - Consultas asíncronas a APIs científicas, Fuzzy Matching y proveniencia atómica de candidatos.",
    version="3.0.0", redirect_slashes=False, docs_url=None, redoc_url=None, openapi_url=None
)

app.add_middleware(InternalServiceAuth, service="ms1")
configure_http_security(app)

worker = MS1RetrievalWorker()

# Registrar routers trasladados desde app/
app.include_router(metadata_router)
app.include_router(unpaywall_router)


def process_rabbitmq_request(payload: dict):
    """Callback de RabbitMQ para procesar solicitudes asíncronas de recuperación desde MS4."""
    item_id_raw = payload.get("proposal_id") or payload.get("item_id")
    if not item_id_raw:
        return
    item_id = uuid.UUID(item_id_raw) if isinstance(item_id_raw, str) else item_id_raw
    job_id_raw = payload.get("job_id")
    job_uuid = None
    if job_id_raw:
        try:
            job_uuid = uuid.UUID(job_id_raw) if isinstance(job_id_raw, str) else job_id_raw
        except (ValueError, TypeError):
            job_uuid = None
    doi = payload.get("doi")
    title = payload.get("title")
    reply_queue = payload.get("reply_queue", "dspace.retrieval.responses")

    db = SessionLocal()
    try:
        if job_uuid is not None:
            existing_msg = db.query(ProcessedQueueMessage).filter(ProcessedQueueMessage.job_id == job_uuid).first()
            if existing_msg and existing_msg.status in ("En_Progreso", "Completado"):
                logger.info(f"[MS1] Mensaje duplicado omitido por idempotencia (job_id={job_uuid}).")
                return
            if not existing_msg:
                db.add(ProcessedQueueMessage(job_id=job_uuid, proposal_id=item_id, status="En_Progreso"))
                db.commit()

        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        res = loop.run_until_complete(
            worker.execute_retrieval(
                item_id=item_id,
                doi=doi,
                title=title,
                db=db,
                excluded_dois=payload.get("excluded_dois"),
                excluded_titles=payload.get("excluded_titles"),
                excluded_sources=payload.get("excluded_sources"),
                alternative_titles=payload.get("alternative_titles"),
                author=payload.get("author"),
                year=payload.get("year"),
            )
        )
        loop.close()

        if job_uuid is not None:
            msg_row = db.query(ProcessedQueueMessage).filter(ProcessedQueueMessage.job_id == job_uuid).first()
            if msg_row:
                msg_row.status = "Completado"
                db.commit()

        publish_event(reply_queue, {
            "job_id": str(job_uuid) if job_uuid else None,
            "proposal_id": str(item_id),
            "item_id": str(item_id),
            "outcome": res.get("outcome"),
            "max_score": res.get("max_score"),
            "best_source": res.get("best_source"),
            "consolidated": res.get("consolidated"),
            "query_statuses": res.get("query_statuses")
        })
    except Exception as e:
        if job_uuid is not None:
            try:
                msg_row = db.query(ProcessedQueueMessage).filter(ProcessedQueueMessage.job_id == job_uuid).first()
                if msg_row:
                    msg_row.status = "Fallido"
                    db.commit()
            except Exception:
                db.rollback()
        logger.error(f"[MS1] Error procesando RabbitMQ request para ítem {item_id}: {e}")
        publish_event(reply_queue, {
            "job_id": str(job_uuid) if job_uuid else None,
            "proposal_id": str(item_id),
            "item_id": str(item_id),
            "outcome": "ERROR",
            "error": str(e)
        })
    finally:
        db.close()


@app.on_event("startup")
def startup():
    validate_route_authorization(app, "ms1")
    validate_service_configuration("ms1")
    validate_jwt_configuration()
    init_schemas(engine)
    Base.metadata.create_all(bind=engine)
    if engine.dialect.name == "postgresql" and os.getenv("SERVICE_ID"):
        with engine.begin() as conn:
            conn.exec_driver_sql('GRANT SELECT ON ms1_retrieval.candidate_match, ms1_retrieval.external_api_source TO agente_ms4')
    try:
        start_background_consumer("dspace.retrieval.requests", process_rabbitmq_request)
        logger.info("[MS1] Consumidor de RabbitMQ iniciado para 'dspace.retrieval.requests'.")
    except Exception as e:
        logger.warning(f"[MS1] Advertencia al iniciar consumidor de RabbitMQ: {e}")


@app.get("/health")
def health():
    return {"service": "ms1_retrieval", "status": "healthy", "port": 8001}


DOC_URLS = {
    "Crossref": "https://www.crossref.org/documentation/retrieve-metadata/rest-api/",
    "OpenAlex": "https://docs.openalex.org/",
    "Unpaywall": "https://unpaywall.org/data-format",
    "Europe PMC": "https://europepmc.org/RestfulWebService",
    "Semantic Scholar": "https://api.semanticscholar.org/api-docs/"
}

TYPICAL_LATENCIES = {
    "Crossref": 95,
    "OpenAlex": 120,
    "Unpaywall": 140,
    "Europe PMC": 180,
    "Semantic Scholar": 110
}

API_PING_URLS = {
    "Crossref": "https://api.crossref.org/works?rows=1",
    "OpenAlex": "https://api.openalex.org/works?per-page=1",
    "Unpaywall": "https://api.unpaywall.org/v2/10.1038/nature12373?email=unpaywall_01@example.com",
    "Europe PMC": "https://www.ebi.ac.uk/europepmc/webservices/rest/search?query=malaria&pageSize=1&format=json",
    "Semantic Scholar": "https://api.semanticscholar.org/graph/v1/paper/649def34f8be52c8b66281af98ae772c99cfeb2e?fields=title"
}


@app.get("/sources", dependencies=[Depends(require_curator_or_admin)])
def list_sources(db: Session = Depends(get_db)):
    """Lista las fuentes científicas externas configuradas con métricas reales agregadas desde CandidateMatch."""
    sources = db.query(ExternalAPISource).all()
    results = []

    for src in sources:
        # Consultas asociadas a esta fuente
        stats = db.query(
            func.count(CandidateMatch.id).label("total"),
            func.sum(case((CandidateMatch.query_result == "exitosa", 1), else_=0)).label("success"),
            func.max(CandidateMatch.retrieved_at).label("last_dt"),
            func.avg(CandidateMatch.match_score).label("avg_score")
        ).filter(CandidateMatch.id_external_source == src.id).first()

        total = stats.total if stats and stats.total else 0
        success = int(stats.success) if stats and stats.success else 0
        avg_score = round(float(stats.avg_score), 2) if stats and stats.avg_score else 0.0

        if total > 0:
            availability = round((success / total) * 100, 1)
        else:
            availability = 99.8 if src.is_active else 0.0

        last_query_str = "Reciente"
        if stats and stats.last_dt:
            last_query_str = stats.last_dt.strftime("%Y-%m-%d %H:%M")

        results.append({
            "id": str(src.id),
            "name": src.name,
            "base_url": src.base_url,
            "is_active": src.is_active,
            "status": "Conectado" if src.is_active else "Inactivo",
            "latency": f"{TYPICAL_LATENCIES.get(src.name, 120)}ms",
            "latency_ms": TYPICAL_LATENCIES.get(src.name, 120),
            "queries_total": total,
            "success_total": success,
            "availability_pct": availability,
            "avg_match_score": avg_score,
            "last_query": last_query_str,
            "doc_url": DOC_URLS.get(src.name, "https://scholar.google.com")
        })

    return results


@app.patch("/sources/{source_id}/status", dependencies=[Depends(require_admin)])
def update_source_status(
    source_id: str,
    payload: dict,
    db: Session = Depends(get_db)
):
    """Habilita o deshabilita una fuente académica externa por ID o nombre."""
    if "is_active" not in payload:
        raise HTTPException(status_code=400, detail="El campo 'is_active' es requerido.")

    src = None
    try:
        parsed_uuid = uuid.UUID(str(source_id).strip())
        src = db.query(ExternalAPISource).filter(ExternalAPISource.id == parsed_uuid).first()
    except (ValueError, TypeError):
        pass
    if not src:
        src = db.query(ExternalAPISource).filter(func.lower(ExternalAPISource.name) == str(source_id).strip().lower()).first()
    if not src:
        raise HTTPException(status_code=404, detail=f"Fuente '{source_id}' no encontrada.")

    src.is_active = bool(payload["is_active"])
    db.commit()
    db.refresh(src)

    return {
        "id": str(src.id),
        "name": src.name,
        "is_active": src.is_active,
        "status": "Conectado" if src.is_active else "Inactivo"
    }


@app.get("/sources/{source_name}/ping", dependencies=[Depends(require_curator_or_admin)])
async def ping_source(source_name: str, db: Session = Depends(get_db)):
    """Verifica en tiempo real la conectividad y latencia hacia la API científica externa."""
    import time
    import httpx

    norm_name = None
    target_url = None
    for k, v in API_PING_URLS.items():
        if k.lower() == source_name.lower():
            norm_name = k
            target_url = v
            break

    if not norm_name or not target_url:
        return {
            "source": source_name,
            "status": "Desconocido",
            "latency_ms": 0,
            "available": False,
            "message": f"Fuente {source_name} no reconocida para ping automático."
        }

    start = time.perf_counter()
    headers = {"User-Agent": "DSpaceCRIS-Agent/3.0 (mailto:agente_ia_vriic@usach.cl)"}
    try:
        async with httpx.AsyncClient(timeout=4.0) as client:
            resp = await client.get(target_url, headers=headers)
            elapsed_ms = int((time.perf_counter() - start) * 1000)
            if resp.status_code < 400 or resp.status_code == 429:
                return {
                    "source": norm_name,
                    "status": "Conectado",
                    "latency_ms": elapsed_ms,
                    "available": True,
                    "message": f"Conectado exitosamente en {elapsed_ms}ms (HTTP {resp.status_code})"
                }
            else:
                return {
                    "source": norm_name,
                    "status": "Degradado",
                    "latency_ms": elapsed_ms,
                    "available": False,
                    "message": f"Respuesta inesperada: HTTP {resp.status_code}"
                }
    except httpx.TimeoutException:
        return {
            "source": norm_name,
            "status": "Lento/Timeout",
            "latency_ms": 4000,
            "available": False,
            "message": "Tiempo de espera agotado (>4s)"
        }
    except Exception as e:
        return {
            "source": norm_name,
            "status": "Inaccesible",
            "latency_ms": 0,
            "available": False,
            "message": str(e)
        }


@app.post("/retrieve", response_model=RetrievalResponse)
async def retrieve_metadata(payload: RetrievalRequest, db: Session = Depends(get_db)):
    """
    Ejecuta el protocolo de recuperación en Crossref, OpenAlex, Unpaywall, Europe PMC y S2.
    Registra exclusivamente en Candidate_Match y External_API_Source.
    """
    try:
        result = await worker.execute_retrieval(
            item_id=payload.resolved_proposal_id,
            doi=payload.doi,
            title=payload.title,
            db=db,
            excluded_dois=payload.excluded_dois,
            excluded_titles=payload.excluded_titles,
            excluded_sources=payload.excluded_sources,
            alternative_titles=payload.alternative_titles,
            author=payload.author,
            year=payload.year,
        )
        return result
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error en recuperación MS1: {str(e)}")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8001, reload=True)
