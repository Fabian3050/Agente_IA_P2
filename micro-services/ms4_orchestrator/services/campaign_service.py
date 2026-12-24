import asyncio
import logging
import os
import threading
from datetime import datetime
from zoneinfo import ZoneInfo
import uuid
from typing import Optional, Dict, Any
from sqlalchemy import case
from sqlalchemy.orm import Session

from common.database import SessionLocal
from models import EnrichmentProposal, Status, ProposalStatus, CampaignScheduleRun, CampaignRun
from services.audit_outbox import enqueue_audit, SYSTEM_ACTOR_ID
from services.dspace_service import DSpaceService
from services.enrichment_service import EnrichmentService

logger = logging.getLogger("campaign_service")

# Configuración de calendario anual
ANNUAL_CAMPAIGN_ENABLED = os.getenv("ANNUAL_CAMPAIGN_ENABLED", "true").lower() in ("true", "1", "yes")
ANNUAL_CAMPAIGN_MONTH = int(os.getenv("ANNUAL_CAMPAIGN_MONTH", "4"))         # 4 = Abril
ANNUAL_CAMPAIGN_DAY = int(os.getenv("ANNUAL_CAMPAIGN_DAY", "15"))            # 15 de Abril
ANNUAL_CAMPAIGN_HOUR = int(os.getenv("ANNUAL_CAMPAIGN_HOUR", "2"))           # 02:00 AM
ANNUAL_CAMPAIGN_CHECK_INTERVAL_SECONDS = int(os.getenv("ANNUAL_CAMPAIGN_CHECK_INTERVAL_SECONDS", "3600"))


CAMPAIGN_ZONE = ZoneInfo(os.getenv("ANNUAL_CAMPAIGN_TIMEZONE", "America/Santiago"))

def local_now():
    # Naive local calendar value for backwards-compatible API; UTC for persisted events.
    return datetime.now(CAMPAIGN_ZONE).replace(tzinfo=None)

def compute_next_scheduled_run() -> datetime:
    """Calcula la próxima fecha de ejecución programada en base al calendario anual."""
    now = local_now()
    target_year = now.year
    target_date = datetime(target_year, ANNUAL_CAMPAIGN_MONTH, ANNUAL_CAMPAIGN_DAY, ANNUAL_CAMPAIGN_HOUR, 0, 0)
    if now >= target_date:
        target_year += 1
        target_date = datetime(target_year, ANNUAL_CAMPAIGN_MONTH, ANNUAL_CAMPAIGN_DAY, ANNUAL_CAMPAIGN_HOUR, 0, 0)
    return target_date


class AnnualCampaignManager:
    """
    Gestor de la Campaña Anual y Enriquecimiento Autónomo / Manual de publicaciones.
    Garantiza la ejecución en segundo plano sin bloquear el servidor web.
    """

    def __init__(self):
        self.is_running: bool = False
        self.status: str = "IDLE"  # IDLE, SCANNING, ENRICHING, STOPPING, STOPPED, COMPLETED, ERROR
        self.trigger_type: str = "MANUAL"  # SCHEDULED, MANUAL
        self.curator_user: Optional[Dict[str, Any]] = None
        self.total_items: int = 0
        self.processed_items: int = 0
        self.success_count: int = 0
        self.failed_count: int = 0
        self.started_at: Optional[str] = None
        self.completed_at: Optional[str] = None
        self.current_item_title: Optional[str] = None
        self.current_step: str = "Inactivo. Sistema en espera del calendario o ejecución manual."
        self.last_run_year: Optional[int] = None
        self.last_error: Optional[str] = None
        self.stop_requested: bool = False
        self._background_task: Optional[asyncio.Task] = None
        self.run_id = None
        self._run_config = {}
        self.main_loop: Optional[asyncio.AbstractEventLoop] = None

    def set_main_loop(self, loop: asyncio.AbstractEventLoop):
        """Registra el event loop principal de FastAPI para programar corrutinas."""
        self.main_loop = loop

    def get_status(self) -> Dict[str, Any]:
        """Retorna el estado detallado de la campaña y métricas en tiempo real."""
        next_run = compute_next_scheduled_run()
        progress_pct = 0
        if self.total_items > 0:
            progress_pct = round((self.processed_items / self.total_items) * 100, 1)

        return {
            "run_id": str(self.run_id) if self.run_id else None,
            "is_running": self.is_running,
            "status": self.status,
            "trigger_type": self.trigger_type,
            "total_items": self.total_items,
            "processed_items": self.processed_items,
            "success_count": self.success_count,
            "failed_count": self.failed_count,
            "progress_percent": progress_pct,
            "current_step": self.current_step,
            "current_item_title": self.current_item_title,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "last_run_year": self.last_run_year,
            "last_error": self.last_error,
            "next_scheduled_run": next_run.isoformat(),
            "next_scheduled_run_formatted": next_run.strftime("%d/%m/%Y a las %H:%M hrs"),
            "schedule_config": {
                "enabled": ANNUAL_CAMPAIGN_ENABLED,
                "month": ANNUAL_CAMPAIGN_MONTH,
                "day": ANNUAL_CAMPAIGN_DAY,
                "hour": ANNUAL_CAMPAIGN_HOUR,
                "timezone": str(CAMPAIGN_ZONE)
            }
        }

    def start_campaign(
        self,
        classify_with_ai: bool = True,
        auto_harvest: bool = False,
        batch_size: int = 10,
        is_scheduled: bool = False,
        curator_user: Optional[Dict[str, Any]] = None,
        resume=None,
    ) -> Dict[str, Any]:
        """Inicia la campaña de enriquecimiento en segundo plano."""
        if self.is_running:
            return {
                "ok": False,
                "message": "La campaña de enriquecimiento ya se encuentra en ejecución.",
                "status": self.get_status()
            }

        self.is_running = True
        self.status = "SCANNING" if auto_harvest else "ENRICHING"
        self.trigger_type = "SCHEDULED" if is_scheduled else "MANUAL"
        self.curator_user = curator_user
        self.total_items = 0
        self.processed_items = 0
        self.success_count = 0
        self.failed_count = 0
        self.started_at = datetime.utcnow().isoformat()
        self.completed_at = None
        self.current_item_title = None
        self.current_step = "Iniciando campaña de enriquecimiento..."
        self.last_error = None
        self.stop_requested = False

        self.run_id = uuid.UUID(resume["run_id"]) if resume else uuid.uuid4()
        self._run_config = {"classify_with_ai": classify_with_ai, "auto_harvest": auto_harvest,
                            "batch_size": batch_size, "is_scheduled": is_scheduled,
                            "curator_user": curator_user}
        if resume:
            for name in ("total_items", "processed_items", "success_count", "failed_count", "started_at"):
                setattr(self, name, resume.get(name, getattr(self, name)))
        try:
            self._checkpoint()
        except Exception:
            self.is_running = False
            self.status = "ERROR"
            return {"ok": False, "message": "No se pudo guardar el inicio de campaña.", "status": self.get_status()}

        print(f"[CampaignManager] Campaña iniciada ({self.trigger_type}) por {curator_user.get('name') if curator_user else 'Sistema'}", flush=True)

        # Determinar el loop activo para programar la corrutina
        loop = None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            if self.main_loop and self.main_loop.is_running():
                loop = self.main_loop

        if loop and loop.is_running():
            self._background_task = loop.create_task(
                self._execute_campaign_pipeline(
                    classify_with_ai=classify_with_ai,
                    auto_harvest=auto_harvest,
                    batch_size=batch_size,
                    is_scheduled=is_scheduled
                )
            )
        else:
            # Capturar la corrutina antes de iniciar el hilo.
            execute = self._execute_campaign_pipeline
            def run_in_dedicated_thread():
                new_loop = asyncio.new_event_loop()
                asyncio.set_event_loop(new_loop)
                new_loop.run_until_complete(
                    execute(
                        classify_with_ai=classify_with_ai,
                        auto_harvest=auto_harvest,
                        batch_size=batch_size,
                        is_scheduled=is_scheduled
                    )
                )
                new_loop.close()

            t = threading.Thread(target=run_in_dedicated_thread, daemon=True, name="AnnualCampaignWorker")
            t.start()

        return {
            "ok": True,
            "message": "Campaña de enriquecimiento iniciada exitosamente en segundo plano.",
            "status": self.get_status()
        }

    def _checkpoint(self):
        if not self.run_id:
            return
        db = SessionLocal()
        try:
            row = db.get(CampaignRun, self.run_id)
            if not row:
                row = CampaignRun(id=self.run_id, config=self._run_config, progress={}, status=self.status)
                db.add(row)
            row.status = self.status
            row.progress = self.get_status()
            db.commit()
        finally:
            db.close()

    def restore_campaign(self):
        """Resume interrupted work after a process restart, excluding terminal proposals."""
        db = SessionLocal()
        try:
            row = db.query(CampaignRun).order_by(CampaignRun.created_at.desc()).first()
            if not row:
                return
            cfg, progress = dict(row.config), dict(row.progress)
            if row.status in ("SCANNING", "ENRICHING"):
                self.start_campaign(**cfg, resume=progress)
            else:
                for name in ("status", "trigger_type", "total_items", "processed_items", "success_count",
                             "failed_count", "started_at", "completed_at", "current_step", "last_error", "last_run_year"):
                    if name in progress:
                        setattr(self, name, progress[name])
                self.run_id = row.id
                if row.status == "STOPPING":
                    self.status = "STOPPED"
                    self._run_config = cfg
                    self._checkpoint()
        finally:
            db.close()

    def stop_campaign(self) -> Dict[str, Any]:
        """Solicita la detención elegante de la campaña en curso."""
        if not self.is_running:
            return {
                "ok": False,
                "message": "No hay ninguna campaña en ejecución en este momento.",
                "status": self.get_status()
            }

        self.stop_requested = True
        self.status = "STOPPING"
        self.current_step = "Detención solicitada. Concluyendo el registro actual..."
        self._checkpoint()
        print("[CampaignManager] Solicitud de detención recibida.", flush=True)
        return {
            "ok": True,
            "message": "Detención solicitada. La campaña finalizará al concluir el ítem en proceso.",
            "status": self.get_status()
        }

    def reset_state(self) -> Dict[str, Any]:
        """Fuerza el reinicio del estado de la campaña en memoria a Inactivo (IDLE)."""
        if self.is_running:
            return {"ok": False, "message": "Detenga la campaña antes de reiniciar.", "status": self.get_status()}
        self.stop_requested = False
        self.status = "IDLE"
        self.current_step = "Estado de campaña reiniciado a Inactivo."
        self.current_item_title = None
        self._checkpoint()
        print("[CampaignManager] Estado reiniciado forzosamente a IDLE.", flush=True)
        return {"ok": True, "message": "Estado de la campaña reiniciado.", "status": self.get_status()}

    async def _execute_campaign_pipeline(
        self,
        classify_with_ai: bool = True,
        auto_harvest: bool = False,
        batch_size: int = 10,
        is_scheduled: bool = False
    ):
        """Ejecuta el pipeline completo: escaneo opcional si cola vacía, enriquecimiento y auditoría."""
        db: Session = SessionLocal()
        enrichment_service = EnrichmentService()
        dspace_service = DSpaceService()


        try:
            print("[CampaignManager] Iniciando pipeline de campaña...", flush=True)

            target_campaign_states = [
                ProposalStatus.EN_RECUPERACION,
                ProposalStatus.EN_CLASIFICACION,
                ProposalStatus.DETECTADA,
            ]

            # 1. Escaneo inicial de DSpace-CRIS SOLO si auto_harvest está habilitado y la cola está vacía
            if auto_harvest:
                pending_count = (
                    db.query(EnrichmentProposal)
                    .join(Status)
                    .filter(Status.name.in_(target_campaign_states))
                    .count()
                )
                if is_scheduled or pending_count == 0:
                    self.current_step = "Escaneando DSpace-CRIS para detectar publicaciones incompletas..."
                    print(f"[CampaignManager] {self.current_step}", flush=True)
                    try:
                        await dspace_service.count_missing_metadata_optimized(save_to_db=True, use_cache=False, db=db, actor_id=SYSTEM_ACTOR_ID)
                    except Exception as e_scan:
                        logger.warning(f"[CampaignManager] Advertencia en escaneo inicial de DSpace: {e_scan}")
                        raise RuntimeError("No se pudo completar el escaneo institucional") from e_scan
                else:
                    self.current_step = f"Cola detectada con {pending_count} registros pendientes o en proceso. Iniciando enriquecimiento directo..."
                    print(f"[CampaignManager] {self.current_step}", flush=True)

            if self.stop_requested:
                self.status = "STOPPED"
                self.current_step = "Campaña detenida a solicitud del usuario."
                return

            # 2. Consultar registros EN PROCESO (En_recuperacion / En_clasificacion) y PENDIENTES (Detectada)
            # Se priorizan los registros en proceso para concluir su ciclo antes de continuar con los pendientes.
            self.status = "ENRICHING"
            self.current_step = "Consultando registros en proceso y pendientes en la cola..."

            in_progress_priority = case(
                (Status.name.in_([ProposalStatus.EN_RECUPERACION, ProposalStatus.EN_CLASIFICACION]), 0),
                else_=1,
            )
            pending_query = (
                db.query(EnrichmentProposal.id)
                .join(Status)
                .filter(Status.name.in_(target_campaign_states))
                .order_by(in_progress_priority.asc(), EnrichmentProposal.created_at.asc(), EnrichmentProposal.id.asc())
            )
            pending_ids = [row[0] for row in pending_query.all()]
            self.total_items = self.processed_items + len(pending_ids)
            self._checkpoint()
            self.current_step = f"Enriqueciendo {self.total_items} publicaciones (en proceso y pendientes)..."
            print(f"[CampaignManager] Total de publicaciones a procesar: {self.total_items}", flush=True)

            if self.total_items == 0:
                self.current_step = "No se encontraron publicaciones en estado PENDIENTE o EN PROCESO en la cola."
                self.status = "COMPLETED"
                print(f"[CampaignManager] {self.current_step}", flush=True)
                return

            # Snapshot identifiers only; load one ORM object at a time and release after use.
            for pid in pending_ids:
                it = db.get(EnrichmentProposal, pid)
                if not it or not it.is_active or it.status.name not in target_campaign_states:
                    self.total_items -= 1
                    continue
                if self.stop_requested:
                    self.status = "STOPPED"
                    self.current_step = f"Campaña detenida por el usuario tras procesar {self.processed_items}/{self.total_items} publicaciones."
                    print(f"[CampaignManager] {self.current_step}", flush=True)
                    break

                item_title = it.dspace_item.title if it.dspace_item else None
                self.current_item_title = item_title or f"Publicación #{it.id}"
                print(f"[CampaignManager] [{self.processed_items + 1}/{self.total_items}] Procesando #{it.id} ({self.current_item_title[:60]})...", flush=True)

                try:
                    res = await enrichment_service.enrich_item(it, db, classify_with_ai=classify_with_ai)
                    st = res.get("status") if isinstance(res, dict) else "ERROR"
                    if st == "BUSY":
                        self.failed_count += 1
                    elif st in ("EN_REVISION", "COINCIDENCIA_DUDOSA") and not res.get("mensaje_error"):
                        self.success_count += 1
                    else:
                        self.failed_count += 1
                except Exception as e_item:
                    db.rollback()
                    logger.warning(f"[CampaignManager] Error enriqueciendo publicación #{it.id}: {e_item}")
                    print(f"[CampaignManager] Error en publicación #{it.id}: {e_item}", flush=True)
                    self.failed_count += 1

                self.processed_items += 1
                self._checkpoint()
                db.expire_all()
                await asyncio.sleep(0.1)

            if not self.stop_requested:
                self.status = "COMPLETED"
                self.current_step = f"Campaña concluida: {self.processed_items} publicaciones procesadas ({self.success_count} exitosas, {self.failed_count} con alertas)."
                print(f"[CampaignManager] {self.current_step}", flush=True)

            self.completed_at = datetime.utcnow().isoformat()

            # 3. Registrar auditoría institucional inmutable en MS3
            try:
                action_name = "Campaña Anual Programada" if is_scheduled else "Campaña Anual Manual"
                user_id = self.curator_user.get("id") if self.curator_user else None
                user_name = self.curator_user.get("name") if self.curator_user else ("Sistema / Agente Autónomo" if is_scheduled else "Curador VRIIC")
                enqueue_audit(db,
                    action=action_name,
                    user_id=user_id or SYSTEM_ACTOR_ID,
                    new_value={
                        "total_procesados": self.processed_items,
                        "total_objetivo": self.total_items,
                        "exitosos": self.success_count,
                        "fallidos": self.failed_count,
                        "tipo": "Programada (Abril)" if is_scheduled else "Manual a demanda",
                        "resumen": f"{action_name} ejecutada por {user_name}: {self.processed_items} publicaciones procesadas ({self.success_count} enriquecidas exitosamente)."
                    }
                )
                db.commit()
            except Exception as e_aud:
                logger.warning(f"[CampaignManager] Error registrando auditoría en MS3: {e_aud}")

        except Exception as e:
            self.status = "ERROR"
            self.last_error = str(e)
            self.current_step = f"Error en la ejecución de la campaña: {e}"
            logger.error(f"[CampaignManager] Error crítico en campaña: {e}")
            print(f"[CampaignManager] Error crítico: {e}", flush=True)
        finally:
            if is_scheduled and self.status == "COMPLETED" and self.failed_count == 0:
                try:
                    year = local_now().year
                    if not db.get(CampaignScheduleRun, year):
                        db.add(CampaignScheduleRun(year=year))
                    db.commit()
                    self.last_run_year = year
                except Exception:
                    db.rollback()
                    self.status = "ERROR"
                    logger.warning("No se pudo persistir el calendario")
            self.is_running = False
            self.stop_requested = False
            self.completed_at = datetime.utcnow().isoformat()
            try:
                self._checkpoint()
            except Exception:
                logger.exception("No se pudo persistir el checkpoint de finalización")
            finally:
                db.close()

    async def scheduler_worker_loop(self):
        """
        Bucle en segundo plano que vigila el calendario.
        Verifica periódicamente si llegó el mes, día y hora programados (ej. 15 de abril a las 02:00 AM)
        y activa la campaña autónoma si no se ha ejecutado ese año.
        """
        logger.info(f"[CampaignScheduler] Vigilancia activa. Próxima fecha objetivo: Mes {ANNUAL_CAMPAIGN_MONTH}, Día {ANNUAL_CAMPAIGN_DAY}, {ANNUAL_CAMPAIGN_HOUR:02d}:00 hrs.")
        try:
            self.restore_campaign()
        except Exception:
            logger.exception("No se pudo restaurar el checkpoint de campaña")
        while True:
            try:
                await asyncio.sleep(ANNUAL_CAMPAIGN_CHECK_INTERVAL_SECONDS)
                if not ANNUAL_CAMPAIGN_ENABLED:
                    continue

                now = local_now()
                is_target_time = (
                    now.month == ANNUAL_CAMPAIGN_MONTH and
                    now.day == ANNUAL_CAMPAIGN_DAY and
                    now.hour >= ANNUAL_CAMPAIGN_HOUR
                )

                if is_target_time and not self.is_running:
                    db = SessionLocal()
                    try:
                        if db.get(CampaignScheduleRun, now.year):
                            self.last_run_year = now.year
                            continue
                    finally:
                        db.close()
                if is_target_time and self.last_run_year != now.year and not self.is_running:
                    logger.info("[CampaignScheduler] ¡Fecha anual alcanzada! Iniciando Campaña Anual Programada autónomamente...")
                    self.start_campaign(
                        classify_with_ai=True,
                        auto_harvest=True,
                        batch_size=10,
                        is_scheduled=True,
                        curator_user={"name": "Sistema / Agente Autónomo", "id": None}
                    )
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning(f"[CampaignScheduler] Advertencia en ciclo de scheduler: {e}")


# Instancia singleton para compartir entre el router de FastAPI y el ciclo de vida del microservicio
campaign_manager = AnnualCampaignManager()
