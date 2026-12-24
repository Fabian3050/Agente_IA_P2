import sys
import os
import uuid
import logging

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
if CURRENT_DIR not in sys.path:
    sys.path.insert(0, CURRENT_DIR)

COMMON_DIR = os.path.abspath(os.path.join(CURRENT_DIR, "..", "common"))
if os.path.exists(COMMON_DIR) and COMMON_DIR not in sys.path:
    sys.path.insert(0, os.path.abspath(os.path.join(CURRENT_DIR, "..")))

from fastapi import FastAPI, Depends, HTTPException, Query
from common.rbac import require_admin, require_curator_or_admin
from common.http_security import configure_http_security
from sqlalchemy.orm import Session

from common.session_jwt import validate_jwt_configuration
from common.route_authorization import validate_route_authorization
from common.service_auth import InternalServiceAuth, validate_service_configuration
from common.database import get_db, Base, engine, SessionLocal, init_schemas
from common.messaging import start_background_consumer
from models import DetectItemRequest, CurateDecisionRequest, EnrichmentProposal, Status
from services.orchestrator_service import MS4Orchestrator
from services.seed_service import run_full_seeding
from api.proposals_v3_router import router as proposals_v3_router
from api.dspace_router import router as dspace_router

logger = logging.getLogger(__name__)

app = FastAPI(
    title="MS4: Conexión, Orquestación e Integración DSpace-CRIS",
    description="Microservicio 4 - Gateway principal, ciclo de vida formal (10 estados), proveniencia atómica y exportación CSV segura.",
    version="3.0.0", redirect_slashes=False, docs_url=None, redoc_url=None, openapi_url=None
)

app.add_middleware(InternalServiceAuth, service="ms4")
configure_http_security(app)

from services.proposal_adapter import InvalidStateTransitionError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError

@app.exception_handler(InvalidStateTransitionError)
async def invalid_transition(request, exc):
    return JSONResponse({"detail": str(exc)}, status_code=409)

@app.exception_handler(IntegrityError)
async def concurrent_change(request, exc):
    return JSONResponse({"detail": "Conflicto de integridad o concurrencia; vuelva a consultar el registro."}, status_code=409)


orchestrator = MS4Orchestrator()

# Registrar routers trasladados desde app/
app.include_router(proposals_v3_router)
app.include_router(dspace_router)


def process_rabbitmq_response(payload: dict):
    """Callback para procesar respuestas de recuperación emitidas por MS1 vía RabbitMQ."""
    db = SessionLocal()
    try:
        orchestrator.handle_retrieval_response(db, payload)
        logger.info(f"[MS4] Procesada respuesta RabbitMQ para ítem: {payload.get('item_id')}")
    except Exception as e:
        logger.error("[MS4] Error procesando respuesta RabbitMQ en MS4")
        db.rollback()
        raise
    finally:
        db.close()


def recover_dispatches():
    db = SessionLocal()
    try:
        orchestrator.recover_retrieval_dispatches(db)
    finally:
        db.close()


async def audit_delivery_loop():
    import asyncio
    while True:
        db = SessionLocal()
        try:
            await orchestrator.process_outbox_events(db, limit=25)
            await asyncio.to_thread(recover_dispatches)
        except Exception:
            db.rollback()
            logger.warning("No se pudo entregar el outbox de auditoría; se reintentará")
        finally:
            db.close()
        await asyncio.sleep(10)



async def retrieval_classification_loop():
    """Complete recovered publications even when no manual campaign is running."""
    import asyncio
    from models import OutboxEvent, ProposalStatus
    while True:
        await asyncio.sleep(10)
        db = SessionLocal()
        try:
            from services.campaign_service import campaign_manager
            if campaign_manager.is_running:
                continue
            # Probe only the outstanding classification state, then check durable async origin.
            from sqlalchemy import exists
            candidates = db.query(EnrichmentProposal).join(Status).filter(
                Status.name == ProposalStatus.EN_CLASIFICACION, EnrichmentProposal.is_active.is_(True)).all()
            for proposal in candidates:
                if not db.query(OutboxEvent).filter(OutboxEvent.event_type == "RETRIEVAL_REQUEST",
                    OutboxEvent.status == "Enviado", OutboxEvent.payload["proposal_id"].as_string() == str(proposal.id)).first():
                    continue
                await orchestrator.run_pipeline_for_item(db, proposal)
                break
        except Exception:
            db.rollback()
            logger.warning("Clasificación de recuperación pendiente; se reintentará.")
        finally:
            db.close()

@app.on_event("startup")
def startup():
    validate_route_authorization(app, "ms4")
    validate_service_configuration("ms4")
    from config.config import settings
    if os.getenv("APP_ENV", "production") == "production" and not settings.dspace_api_url.startswith("https://"):
        raise RuntimeError("DSpace URL must use HTTPS in production")
    validate_jwt_configuration()
    init_schemas(engine)
    Base.metadata.create_all(bind=engine, tables=[
        table for table in Base.metadata.sorted_tables if table.schema == "ms4_orchestrator"
    ])

    try:
        db = SessionLocal()
        run_full_seeding(db)
        db.close()
    except Exception as e:
        logger.warning(f"[MS4] Advertencia al sembrar catálogo de estados: {e}")

    try:
        start_background_consumer("dspace.retrieval.responses", process_rabbitmq_response)
        logger.info("[MS4] Consumidor de RabbitMQ iniciado para 'dspace.retrieval.responses'.")
    except Exception as e:
        logger.warning(f"[MS4] Advertencia al iniciar consumidor de RabbitMQ: {e}")

    try:
        import asyncio
        try:
            from services.campaign_service import campaign_manager
        except ImportError:
            from campaign_service import campaign_manager
        loop = asyncio.get_event_loop()
        campaign_manager.set_main_loop(loop)
        loop.create_task(campaign_manager.scheduler_worker_loop())
        loop.create_task(audit_delivery_loop())
        loop.create_task(retrieval_classification_loop())
        logger.info("[MS4] Vigilancia del Scheduler de Campaña Anual iniciada exitosamente.")
    except Exception as e:
        logger.warning(f"[MS4] Advertencia al iniciar scheduler de campaña anual: {e}")


@app.get("/health")
def health():
    return {"service": "ms4_orchestrator", "status": "healthy", "port": 8000}


@app.post("/detect", dependencies=[Depends(require_curator_or_admin)])
def detect_publication(payload: DetectItemRequest, db: Session = Depends(get_db)):
    """
    Bloque 1: Monitoreo e Idempotencia temprana.
    Evalúa si la publicación tiene una propuesta activa antes de iniciar trabajo.
    """
    item, msg = orchestrator.handle_detection(
        db=db,
        uuid_dspace=payload.uuid_dspace,
        doi=payload.doi,
        title=payload.title,
        last_modified_dspace=payload.last_modified_dspace,
        force_reprocess=payload.force_reprocess,
        original_fields=payload.original_fields,
    )
    return {
        "item_id": str(item.id) if item else None,
        "status": item.status.name if item and item.status else None,
        "message": msg
    }


@app.post("/pipeline/{item_id}", dependencies=[Depends(require_curator_or_admin)])
async def execute_pipeline(item_id: uuid.UUID, db: Session = Depends(get_db)):
    """
    Orquesta las llamadas a MS1 (Recuperación) y MS2 (Clasificación).
    """
    item = db.query(EnrichmentProposal).filter(EnrichmentProposal.id == item_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Ítem no encontrado")

    result = await orchestrator.run_pipeline_for_item(db, item)
    return result


@app.post("/curate/{item_id}", dependencies=[Depends(require_curator_or_admin)])
async def curate_publication(
    item_id: uuid.UUID,
    payload: CurateDecisionRequest,
    db: Session = Depends(get_db),
    claims: dict = Depends(require_curator_or_admin),
):
    """
    Bloque 4: Decisión de curaduría humana con revalidación de concurrencia y registro en MS3.
    """
    item = db.query(EnrichmentProposal).filter(EnrichmentProposal.id == item_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Ítem no encontrado")

    from services.dspace_service import live_curation_snapshot
    result = await orchestrator.apply_curation(
        db=db,
        item=item,
        user_id=uuid.UUID(claims["sub"]),
        decision=payload.decision,
        edited_fields=payload.edited_fields,
        rejection_reason=payload.rejection_reason,
        **await live_curation_snapshot(db, item, payload.decision),
    )
    return result


@app.post("/export-csv", dependencies=[Depends(require_curator_or_admin)])
async def export_csv(db: Session = Depends(get_db), claims: dict = Depends(require_curator_or_admin)):
    """
    Bloque 5: Exportación masiva segura con CERO celdas vacías agrupadas por combinación.
    """
    from services.dspace_service import live_export_checker
    batches = orchestrator.export_csv_zero_empty_cells(db, await live_export_checker(db), user_id=claims["sub"])
    return {"total_batches": len(batches), "batches": batches}


@app.post("/batches/{batch_filename}/pre-import-check", dependencies=[Depends(require_admin)])
async def pre_import_check(batch_filename: str, db: Session = Depends(get_db)):
    """
    Verificación previa a la carga por el Administrador:
    Reconcilia los ítems del lote contra DSpace-CRIS y regenera el CSV limpio si hubo cambios.
    """
    from services.dspace_service import live_export_checker
    from models import DSpaceSyncLog
    ids = [log.id_proposal for log in db.query(DSpaceSyncLog).filter_by(batch_filename=batch_filename, sync_type="Export_CSV").all()]
    props = db.query(EnrichmentProposal).filter(EnrichmentProposal.id.in_(ids)).all()
    checker = await live_export_checker(db, props)
    res = orchestrator.pre_import_check_batch(db, batch_filename=batch_filename, dspace_live_checker=checker)
    if "error" in res:
        raise HTTPException(status_code=404, detail=res["error"])
    return res


@app.post("/batches/{batch_filename}/verify", dependencies=[Depends(require_admin)])
async def verify_batch(batch_filename: str, db: Session = Depends(get_db)):
    from models import DSpaceSyncLog
    from services.dspace_service import live_export_checker
    from models import ProposalStatus
    ids = [r[0] for r in db.query(DSpaceSyncLog.id_proposal).filter_by(
        batch_filename=batch_filename, sync_type="Export_CSV").distinct().all()]
    if not ids:
        raise HTTPException(404, "Lote no encontrado")
    results = []
    for pid in ids:
        try:
            item = db.get(EnrichmentProposal, pid)
            latest = db.query(DSpaceSyncLog).filter_by(id_proposal=pid, sync_type="Export_CSV").order_by(
                DSpaceSyncLog.synced_at.desc()).first()
            if item.status.name != ProposalStatus.EXPORTADA or latest.batch_filename != batch_filename:
                results.append({"id": str(pid), "result": "LOTE_NO_VIGENTE"})
                continue
            live = (await live_export_checker(db, [item]))(item.dspace_item.uuid_dspace)
            results.append(orchestrator.mark_as_loaded(db, pid, dspace_live_fields=live["fields"],
                                                       expected_batch=batch_filename))
        except Exception:
            db.rollback()
            results.append({"id": str(pid), "result": "ERROR_VERIFICACION"})
    return {"total": len(ids), "closed": sum(r["result"] == "CERRADA" for r in results),
            "results": results}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
