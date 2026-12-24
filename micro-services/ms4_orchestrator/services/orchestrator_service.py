import csv
import io
import json as _json
import uuid
import logging
import asyncio
import threading
from datetime import datetime, timedelta
from typing import Dict, Any, List, Optional, Tuple, Callable
from collections import defaultdict
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from models import (
    DSpaceItem, EnrichmentProposal, ProposalStatusHistory,
    Status, ProposalStatus, FieldProposal, ProposalFunding,
    ItemCategory, CategoryCatalog, Job, DSpaceSyncLog, OutboxEvent
)
from clients.ms_clients import MS1Client, MS2Client, MS3Client
from common.messaging import publish_event
from services.proposal_adapter import (
    CSV_EXPIRATION_DAYS,
    transition_proposal,
    expire_stale_exported_proposals,
    parse_dspace_live_result,
    reconcile_proposal_with_dspace,
    upsert_item_categories,
    get_proposal_categories_by_scheme, get_or_create_status, require_state, lock_proposal, InvalidStateTransitionError, upsert_field_proposal, DSPACE_RECONCILABLE_FIELDS, OCDE_DSPACE_FIELD, ODS_DSPACE_FIELD, _normalize_field_value,
)

logger = logging.getLogger(__name__)
_PIPELINE_LOCK = threading.Lock()
_PIPELINE_ACTIVE = set()


class MS4Orchestrator:
    """
    Microservicio 4: Orquestación del ciclo de vida formal v4,
    idempotencia temprana, proveniencia atómica, concurrencia y exportación CSV segura en 2 pasos.
    """

    def __init__(self):
        self.ms1 = MS1Client()
        self.ms2 = MS2Client()
        self.ms3 = MS3Client()

    def get_status_by_name(self, db: Session, name: str) -> Status:
        return get_or_create_status(db, name)

    def _transition_status(
        self,
        db: Session,
        proposal: EnrichmentProposal,
        new_status_name: str,
        trigger_event: str,
    ) -> Status:
        return transition_proposal(db, proposal, new_status_name, trigger_event=trigger_event)

    def _get_field_map(self, proposal: EnrichmentProposal) -> Dict[str, str]:
        out: Dict[str, str] = {}
        for fp in proposal.field_proposals:
            val = fp.final_value if fp.final_value is not None else fp.proposed_value
            if val is not None:
                out[fp.field_name] = val
        return out

    # -------------------------------------------------------------------------
    # 1. IDEMPOTENCIA TEMPRANA Y DETECCIÓN
    # -------------------------------------------------------------------------
    def handle_detection(
        self, db: Session, uuid_dspace: str, doi=None, title=None,
        last_modified_dspace=None, force_reprocess=False, original_fields=None,
        *, start_recovery=True, commit=True, trigger_event="Deteccion_inicial",
    ) -> Tuple[Optional[EnrichmentProposal], str]:
        """Única puerta de creación de versiones. El escaneo nunca fuerza un rechazo."""
        uuid_dspace = str(uuid_dspace or "").strip()
        if not uuid_dspace:
            raise InvalidStateTransitionError("Se requiere el identificador de DSpace.")
        item = db.query(DSpaceItem).filter_by(uuid_dspace=uuid_dspace).with_for_update().first()
        if item is None:
            try:
                with db.begin_nested():
                    item = DSpaceItem(uuid_dspace=uuid_dspace, doi=doi, title=title,
                                      last_modified_dspace=last_modified_dspace)
                    db.add(item)
                    db.flush()
            except IntegrityError:
                item = db.query(DSpaceItem).filter_by(uuid_dspace=uuid_dspace).with_for_update().one()
        active = db.query(EnrichmentProposal).filter_by(id_dspace_item=item.id, is_active=True).first()
        if active:
            return None, f"OMITIDO_IDEMPOTENCIA: Ítem {uuid_dspace} en estado activo '{active.status.name}'"
        latest = (db.query(EnrichmentProposal).filter_by(id_dspace_item=item.id)
                  .order_by(EnrichmentProposal.proposal_number.desc()).first())
        if latest:
            previous = latest.status.name
            if previous == ProposalStatus.RECHAZADA and not force_reprocess:
                return None, "OMITIDO: Rechazada por curador"
            if previous in (ProposalStatus.INVALIDADA, ProposalStatus.CERRADA) and not force_reprocess:
                if not last_modified_dspace or item.last_modified_dspace == last_modified_dspace:
                    return None, "OMITIDO: Propuesta terminal sin cambios"
            if previous not in ProposalStatus.TERMINAL_STATES:
                return None, "OMITIDO: Propuesta no terminal existente"
        if title:
            item.title = title
        if doi:
            item.doi = doi
        if last_modified_dspace:
            item.last_modified_dspace = last_modified_dspace
        st = self.get_status_by_name(db, ProposalStatus.DETECTADA)
        new_prop = EnrichmentProposal(id_dspace_item=item.id, id_status=st.id,
                                      proposal_number=(latest.proposal_number + 1 if latest else 1), is_active=True)
        db.add(new_prop)
        db.flush()
        db.add(ProposalStatusHistory(id_proposal=new_prop.id, from_status_id=None,
                                    to_status_id=st.id, trigger_event=trigger_event))
        for name, val in (original_fields or {}).items():
            upsert_field_proposal(db, new_prop, name, original_dspace_value=val)
        if start_recovery:
            self._transition_status(db, new_prop, ProposalStatus.EN_RECUPERACION, "Inicio_recuperacion")
        if commit:
            db.commit()
            db.refresh(new_prop)
        return new_prop, "CREADA_Y_EN_RECUPERACION" if start_recovery else "CREADA_DETECTADA"

    handle_detected_item = handle_detection

    # -------------------------------------------------------------------------
    # 2. COMUNICACIÓN ASÍNCRONA VIA RABBITMQ (MS4 -> MS1)
    # -------------------------------------------------------------------------
    ACTIVE_RETRIEVAL_SOURCES = ("Crossref", "OpenAlex", "Unpaywall", "Europe PMC", "Semantic Scholar")

    def _collect_reprocess_exclusions(
        self,
        db: Session,
        dspace_item: Optional[DSpaceItem],
        current_proposal_id: Optional[uuid.UUID] = None,
    ) -> Dict[str, List[str]]:
        """Extrae DOIs, títulos y fuentes de propuestas rechazadas previas del mismo DSpaceItem."""
        excluded_dois: List[str] = []
        excluded_titles: List[str] = []
        excluded_sources: List[str] = []
        if not dspace_item:
            return {"excluded_dois": excluded_dois, "excluded_titles": excluded_titles, "excluded_sources": excluded_sources}

        st_rech = db.query(Status).filter(Status.name == ProposalStatus.RECHAZADA).first()
        if not st_rech:
            return {"excluded_dois": excluded_dois, "excluded_titles": excluded_titles, "excluded_sources": excluded_sources}

        q = db.query(EnrichmentProposal).filter(
            EnrichmentProposal.id_dspace_item == dspace_item.id,
            EnrichmentProposal.id_status == st_rech.id,
        )
        if current_proposal_id:
            q = q.filter(EnrichmentProposal.id != current_proposal_id)

        rejected_props = q.all()
        if not rejected_props:
            return {"excluded_dois": excluded_dois, "excluded_titles": excluded_titles, "excluded_sources": excluded_sources}

        seen_dois, seen_titles, seen_sources = set(), set(), set()
        for prev_prop in rejected_props:
            for fp in (prev_prop.field_proposals or []):
                if fp.field_name == "metadatos_recuperados" and (fp.final_value or fp.proposed_value):
                    try:
                        meta = _json.loads(fp.final_value or fp.proposed_value)
                        if isinstance(meta, dict):
                            for key, dest, seen in (("excluded_dois", excluded_dois, seen_dois),
                                                    ("excluded_titles", excluded_titles, seen_titles),
                                                    ("excluded_sources", excluded_sources, seen_sources)):
                                for value in meta.get(key) or []:
                                    if str(value).lower() not in seen:
                                        seen.add(str(value).lower())
                                        dest.append(str(value))
                            m_doi = str(meta.get("doi") or "").strip()
                            if m_doi and m_doi.lower() not in seen_dois:
                                seen_dois.add(m_doi.lower())
                                excluded_dois.append(m_doi)
                            m_title = str(meta.get("title") or "").strip()
                            if m_title and m_title.lower() not in seen_titles:
                                seen_titles.add(m_title.lower())
                                excluded_titles.append(m_title)
                            for s in (meta.get("sources") or []):
                                s_str = str(s).strip()
                                if s_str and s_str.lower() not in seen_sources:
                                    seen_sources.add(s_str.lower())
                                    excluded_sources.append(s_str)
                    except Exception:
                        pass
                elif fp.field_status == "Rechazado" and fp.source:
                    for part in str(fp.source).split(","):
                        s_str = part.strip()
                        if s_str and s_str.lower() not in seen_sources and s_str != "Curador":
                            seen_sources.add(s_str.lower())
                            excluded_sources.append(s_str)
        return {
            "excluded_dois": excluded_dois,
            "excluded_titles": excluded_titles,
            "excluded_sources": excluded_sources,
        }

    def _extract_disambiguation_context(self, proposal: EnrichmentProposal) -> Tuple[List[str], Optional[str], Optional[int]]:
        """Extrae títulos alternativos (dc.title.alternative), primer autor y año para desambiguación en MS1."""
        fmap = {fp.field_name: fp for fp in (proposal.field_proposals or [])}
        alt_title_fp = fmap.get("dc.title.alternative")
        alt_titles: List[str] = []
        if alt_title_fp and alt_title_fp.original_dspace_value:
            alt_titles = [t.strip() for t in str(alt_title_fp.original_dspace_value).split("||") if t.strip()]
        author_fp = fmap.get("dc.contributor.author")
        first_author = author_fp.original_dspace_value if author_fp else None
        year_fp = fmap.get("dc.date.issued")
        pub_year = None
        if year_fp and year_fp.original_dspace_value:
            try:
                pub_year = int(str(year_fp.original_dspace_value).strip()[:4])
            except ValueError:
                pub_year = None
        return alt_titles, first_author, pub_year

    def dispatch_retrieval_async(self, db: Session, proposal: EnrichmentProposal) -> bool:
        proposal = lock_proposal(db, proposal)
        require_state(proposal, ProposalStatus.DETECTADA, ProposalStatus.EN_RECUPERACION)
        active = db.query(Job).filter_by(id_proposal=proposal.id, stage="Recuperacion", status="En_Progreso").first()
        if active:
            return False
        self._transition_status(db, proposal, ProposalStatus.EN_RECUPERACION, "Despacho_RabbitMQ_MS1")
        source_jobs: Dict[str, str] = {}
        primary_job_id = uuid.uuid4()
        for idx, src_name in enumerate(self.ACTIVE_RETRIEVAL_SOURCES):
            j_id = primary_job_id if idx == 0 else uuid.uuid4()
            job = Job(id=j_id, id_proposal=proposal.id, stage="Recuperacion", source=src_name, status="En_Progreso")
            db.add(job)
            source_jobs[src_name] = str(j_id)
        dspace_item = proposal.dspace_item
        exclusions = self._collect_reprocess_exclusions(db, dspace_item, current_proposal_id=proposal.id)
        alt_titles, first_author, pub_year = self._extract_disambiguation_context(proposal)
        payload = {
            "job_id": str(primary_job_id),
            "source_jobs": source_jobs,
            "proposal_id": str(proposal.id),
            "item_id": str(proposal.id),
            "uuid_dspace": dspace_item.uuid_dspace if dspace_item else "",
            "doi": dspace_item.doi if dspace_item else None,
            "title": dspace_item.title if dspace_item else None,
            "alternative_titles": alt_titles,
            "author": first_author,
            "year": pub_year,
            "excluded_dois": exclusions["excluded_dois"],
            "excluded_titles": exclusions["excluded_titles"],
            "excluded_sources": exclusions["excluded_sources"],
            "reply_queue": "dspace.retrieval.responses",
        }
        event = OutboxEvent(event_id=primary_job_id, event_type="RETRIEVAL_REQUEST",
                            payload=payload, status="Pendiente")
        db.add(event)
        db.commit()  # jobs and message are durable together, before attempting transport
        return self._deliver_retrieval_event(db, event.event_id)

    def _deliver_retrieval_event(self, db, event_id):
        """Same idempotency key on each publish; until response, retry after a lease."""
        event = db.query(OutboxEvent).filter_by(event_id=event_id, event_type="RETRIEVAL_REQUEST").first()
        if event is None:
            return False
        payload = event.payload
        proposal = db.query(EnrichmentProposal).filter_by(id=uuid.UUID(payload["proposal_id"])).first()
        if proposal is None:
            return False
        proposal = lock_proposal(db, proposal)
        event = db.query(OutboxEvent).filter_by(event_id=event_id).populate_existing().with_for_update().one()
        if event.status != "Pendiente":
            db.commit()
            return False
        if not proposal.is_active or proposal.status.name != ProposalStatus.EN_RECUPERACION:
            event.status = "Fallido"
            db.commit()
            return False
        now = datetime.utcnow()
        # Delivery attempts persist; successful publish waits for response before resending.
        delay = timedelta(minutes=5) if event.last_error is None else timedelta(seconds=30)
        if event.processed_at and event.processed_at + delay > now:
            db.commit()
            return True
        if event.created_at < now - timedelta(minutes=30):
            for j in db.query(Job).filter(Job.id.in_([uuid.UUID(x) for x in payload["source_jobs"].values()])).all():
                j.status = "Fallido"
                j.last_error = "Recuperación sin respuesta dentro del plazo"
            event.status = "Fallido"
            self._transition_status(db, proposal, ProposalStatus.EN_REVISION, "MS1_error_max_reintentos")
            db.commit()
            return False
        try:
            published = bool(publish_event("dspace.retrieval.requests", payload))
        except Exception:
            published = False
        event.retry_count += 1
        event.processed_at = now
        event.last_error = None if published else "Publicación pendiente de reintento"
        db.commit()
        return published

    def recover_retrieval_dispatches(self, db, limit=25):
        ids = [r[0] for r in db.query(OutboxEvent.event_id).filter_by(
            event_type="RETRIEVAL_REQUEST", status="Pendiente"
        ).order_by(OutboxEvent.processed_at.asc().nullsfirst()).limit(limit).all()]
        for event_id in ids:
            self._deliver_retrieval_event(db, event_id)
        stale = db.query(Job.id_proposal).filter(
            Job.stage == "Recuperacion", Job.source.isnot(None), Job.status == "En_Progreso",
            Job.updated_at < datetime.utcnow() - timedelta(minutes=30)).distinct().limit(limit).all()
        for (pid,) in stale:
            proposal = db.get(EnrichmentProposal, pid)
            if not proposal:
                continue
            proposal = lock_proposal(db, proposal)
            if db.query(OutboxEvent).filter(OutboxEvent.event_type == "RETRIEVAL_REQUEST",
                    OutboxEvent.status == "Pendiente", OutboxEvent.payload["proposal_id"].as_string() == str(pid)).first():
                db.commit()
                continue
            if proposal.is_active and proposal.status.name == ProposalStatus.EN_RECUPERACION:
                for j in db.query(Job).filter_by(id_proposal=pid, stage="Recuperacion", status="En_Progreso").all():
                    j.status = "Fallido"
                    j.last_error = "Trabajo anterior sin mensaje recuperable; requiere reencolado"
                self._transition_status(db, proposal, ProposalStatus.EN_REVISION, "MS1_error_max_reintentos")
            db.commit()

    def handle_retrieval_response(self, db: Session, payload: Dict[str, Any]) -> None:
        prop_id_raw = payload.get("proposal_id") or payload.get("item_id")
        if not prop_id_raw:
            return

        prop_id = uuid.UUID(prop_id_raw) if isinstance(prop_id_raw, str) else prop_id_raw
        proposal = db.query(EnrichmentProposal).filter(EnrichmentProposal.id == prop_id).first()
        if not proposal:
            logger.warning(f"[MS4] Propuesta {prop_id} no encontrada para respuesta de recuperación.")
            return

        proposal = lock_proposal(db, proposal)
        if not proposal.is_active or proposal.status.name != ProposalStatus.EN_RECUPERACION:
            return
        if not payload.get("job_id"):
            return
        event = db.query(OutboxEvent).filter_by(event_id=uuid.UUID(str(payload["job_id"])), event_type="RETRIEVAL_REQUEST").first()
        if event is None or event.status != "Pendiente" or event.payload.get("proposal_id") != str(proposal.id):
            return
        if payload.get("job_id"):
            matching = db.query(Job).filter_by(id=uuid.UUID(str(payload["job_id"])), id_proposal=proposal.id).first()
            if matching is None or matching.status != "En_Progreso":
                return
        jobs = (
            db.query(Job)
            .filter(Job.id.in_([uuid.UUID(x) for x in event.payload["source_jobs"].values()]))
            .order_by(Job.created_at.desc())
            .all()
        )
        event.status = "Enviado"
        event.processed_at = datetime.utcnow()
        query_statuses = payload.get("query_statuses") or {}
        for j in jobs:
            if j.source and j.source in query_statuses:
                st_q = query_statuses[j.source]
                if st_q in ("exitosa", "sin_datos", "descartada", "deshabilitada", "excluida"):
                    j.status = "Completado"
                elif st_q == "fallida":
                    j.retry_count += 1
                    j.status = "Fallido"
                    j.last_error = payload.get("error", f"Falla en fuente {j.source}")

        outcome = payload.get("outcome")
        consolidated = payload.get("consolidated") or {}
        upsert_field_proposal(db, proposal, "metadatos_recuperados", proposed_value={
            "best_source": payload.get("best_source"), "max_score": payload.get("max_score"),
            "doi": consolidated.get("doi"), "outcome": outcome, "query_statuses": query_statuses, "keyword_sources": consolidated.get("keyword_sources"), "sources": consolidated.get("sources")}, source="MS1")

        if outcome == "COINCIDENCIA_DUDOSA":
            if consolidated:
                self._apply_consolidated_metadata(db, proposal, consolidated)
            self._transition_status(db, proposal, ProposalStatus.COINCIDENCIA_DUDOSA, "MS1_coincidencia_dudosa")
            for j in jobs:
                if j.status == "En_Progreso":
                    j.status = "Completado"
                j.last_error = "Coincidencia dudosa: pendiente de validación humana"
            db.commit()
            return

        if outcome in ["DESCARTADA", "SIN_DATOS", "ERROR"]:
            for j in jobs:
                if j.status == "En_Progreso":
                    j.retry_count += 1
                    j.status = "Fallido" if outcome == "ERROR" else "Completado"
                    j.last_error = payload.get("error", f"Resultado {outcome}") if outcome == "ERROR" else None
            if outcome == "ERROR":
                self._transition_status(db, proposal, ProposalStatus.EN_REVISION, "MS1_ERROR")
            else:
                # Even without external results, the original abstract can be classified.
                self._transition_status(db, proposal, ProposalStatus.EN_CLASIFICACION, "MS1_consolidado")
            db.commit()
            return

        self._apply_consolidated_metadata(db, proposal, consolidated)
        for j in jobs:
            if j.status == "En_Progreso":
                j.status = "Completado"
        self._transition_status(db, proposal, ProposalStatus.EN_CLASIFICACION, "MS1_consolidado")
        db.commit()

    def _upsert_field_proposal(
        self,
        db: Session,
        proposal_id: uuid.UUID,
        field_name: str,
        value: Any,
        source: Optional[str],
        rule: Optional[str],
        original_dspace_value: Optional[str] = None,
    ) -> None:
        if not value:
            return
        val_str = " || ".join(str(x) for x in value) if isinstance(value, list) else str(value)
        if not val_str.strip():
            return

        existing = (
            db.query(FieldProposal)
            .filter(FieldProposal.id_proposal == proposal_id, FieldProposal.field_name == field_name)
            .first()
        )
        if existing:
            if existing.field_status in ("Invalidado", "Cargado", "Rechazado") or _normalize_field_value(existing.original_dspace_value):
                return
            if existing.original_dspace_value is None and original_dspace_value is not None:
                existing.original_dspace_value = original_dspace_value
            existing.proposed_value = val_str
            if not existing.is_edited_by_curator:
                existing.final_value = val_str
            existing.source = source
            existing.rule_applied = rule
            existing.retrieved_at = datetime.utcnow()
        else:
            db.add(FieldProposal(
                id_proposal=proposal_id,
                field_name=field_name,
                original_dspace_value=original_dspace_value,
                proposed_value=val_str,
                source=source,
                rule_applied=rule,
                final_value=val_str,
            ))

    def _apply_consolidated_metadata(
        self,
        db: Session,
        proposal: EnrichmentProposal,
        consolidated: Dict[str, Any],
        original_fields: Optional[Dict[str, Optional[str]]] = None,
    ) -> None:
        if consolidated.get("doi") and proposal.dspace_item and not proposal.dspace_item.doi:
            self._upsert_field_proposal(db, proposal.id, "dc.identifier.doi", consolidated["doi"], "MS1", "doi_candidato")

        from services.dspace_service import normalize_license
        orig_map = original_fields or {}
        fields_to_save = [
            ("dc.description.abstract", consolidated.get("abstract"), consolidated.get("abstract_source") or "MS1", "prioridad_abstract"),
            ("dc.subject", list(consolidated["keyword_sources"]) if consolidated.get("keyword_sources") else consolidated.get("author_keywords"), ", ".join(sorted({src for sources in (consolidated.get("keyword_sources") or {}).values() for src in sources})) or "MS1", "palabras_clave_por_valor" if consolidated.get("keyword_sources") else "palabras_clave_autor"),
            ("cris.concept", consolidated.get("automated_concepts"), "OpenAlex", "conceptos_algoritmicos"),
            ("dc.rights.accessRights", consolidated.get("oa_status"), consolidated.get("oa_source") or "MS1", "open_access_estandar"),
            ("dc.rights.uri", normalize_license(consolidated.get("license")), consolidated.get("license_source") or "MS1", "licencia_estandar"),
            ("oaire.version", consolidated.get("version_type"), consolidated.get("version_source") or "MS1", "version_manuscrito"),
        ]
        for f_name, val, src, rule in fields_to_save:
            self._upsert_field_proposal(
                db, proposal.id, f_name, val, src, rule,
                original_dspace_value=orig_map.get(f_name),
            )

        db.query(ProposalFunding).filter_by(id_proposal=proposal.id).filter(ProposalFunding.is_approved == False).delete(synchronize_session=False)
        funders_list = consolidated.get("funders") or []
        if funders_list:
            for f in funders_list:
                ag = f.get("agency") if isinstance(f, dict) else None
                if ag:
                    db.add(ProposalFunding(
                        id_proposal=proposal.id,
                        funding_agency=str(ag)[:255],
                        funding_id=str(f.get("funding_id"))[:100] if f.get("funding_id") else None,
                        funding_grant_number=str(f.get("grant_number"))[:100] if f.get("grant_number") else None,
                        source=str(f.get("source") or consolidated.get("funding_source") or "MS1")[:100],
                    ))
        elif consolidated.get("funding_agency"):
            db.add(ProposalFunding(
                id_proposal=proposal.id,
                funding_agency=str(consolidated["funding_agency"])[:255],
                funding_id=str(consolidated.get("funding_id"))[:100] if consolidated.get("funding_id") else None,
                funding_grant_number=str(consolidated.get("funding_grant_number"))[:100] if consolidated.get("funding_grant_number") else None,
                source=str(consolidated.get("funding_source") or "Crossref/OpenAlex")[:100],
            ))
        db.flush()

    # -------------------------------------------------------------------------
    # 3. PIPELINE COMPLETO SÍNCRONO / ORQUESTADO
    # -------------------------------------------------------------------------
    async def run_pipeline_for_item(self, db, proposal, classify_with_ai=True, actor_id=None):
        """Ruta común de campaña, ejecución individual y continuación de clasificación."""
        pid = proposal.id
        with _PIPELINE_LOCK:
            if pid in _PIPELINE_ACTIVE:
                return {"status": "BUSY"}
            _PIPELINE_ACTIVE.add(pid)
        conn = None
        locked = False
        try:
            if db.get_bind().dialect.name == "postgresql":
                from sqlalchemy import text
                conn = db.get_bind().connect()
                key = int.from_bytes(pid.bytes[:8], "big", signed=True)
                locked = bool(conn.execute(text("SELECT pg_try_advisory_lock(:key)"), {"key": key}).scalar())
                if not locked:
                    return {"status": "BUSY"}
            proposal = lock_proposal(db, proposal)
            require_state(proposal, ProposalStatus.DETECTADA, ProposalStatus.EN_RECUPERACION, ProposalStatus.EN_CLASIFICACION)
            if proposal.status.name == ProposalStatus.EN_RECUPERACION and db.query(Job).filter_by(
                id_proposal=pid, stage="Recuperacion", status="En_Progreso"
            ).filter(Job.source.isnot(None)).first():
                return {"status": "BUSY"}
            item = proposal.dspace_item
            if proposal.status.name != ProposalStatus.EN_CLASIFICACION:
                self._transition_status(db, proposal, ProposalStatus.EN_RECUPERACION, "Inicio_recuperacion")
                job = self._stage_job(db, proposal, "Recuperacion")
                exclusions = self._collect_reprocess_exclusions(db, item, current_proposal_id=pid)
                alt, author, year = self._extract_disambiguation_context(proposal)
                while job.retry_count < job.max_retries:
                    job.status = "En_Progreso"
                    job.retry_count += 1
                    db.commit()
                    try:
                        res = await self.ms1.retrieve(item_id=pid, doi=item.doi, title=item.title,
                            excluded_dois=exclusions["excluded_dois"], excluded_titles=exclusions["excluded_titles"],
                            excluded_sources=exclusions["excluded_sources"], alternative_titles=alt, author=author, year=year)
                        if res.get("outcome") == "ERROR" or (res.get("query_statuses") and all(v == "fallida" for v in res["query_statuses"].values())):
                            raise RuntimeError("Error de recuperación")
                        outcome = res.get("outcome")
                        consolidated = res.get("consolidated") or {}
                        for source, status in (res.get("query_statuses") or {}).items():
                            sj = Job(id_proposal=pid, stage="Recuperacion", source=source,
                                     status="Fallido" if status == "fallida" else "Completado",
                                     retry_count=(res.get("query_attempts") or {}).get(source, 1),
                                     last_error="Fuente no disponible" if status == "fallida" else None)
                            db.add(sj)
                        upsert_field_proposal(db, proposal, "metadatos_recuperados", proposed_value={
                            "best_source": res.get("best_source"), "max_score": res.get("max_score"),
                            "doi": consolidated.get("doi"), "outcome": outcome,
                            "query_statuses": res.get("query_statuses"), "keyword_sources": consolidated.get("keyword_sources"), "sources": consolidated.get("sources")}, source="MS1")
                        if outcome not in ("DESCARTADA", "SIN_DATOS"):
                            self._apply_consolidated_metadata(db, proposal, consolidated)
                        job.status = "Completado"
                        job.last_error = None
                        self._transition_status(db, proposal,
                            ProposalStatus.COINCIDENCIA_DUDOSA if outcome == "COINCIDENCIA_DUDOSA" else ProposalStatus.EN_CLASIFICACION,
                            "MS1_coincidencia_dudosa" if outcome == "COINCIDENCIA_DUDOSA" else "MS1_consolidado")
                        db.commit()
                        if outcome == "COINCIDENCIA_DUDOSA":
                            return {"status": outcome}
                        break
                    except Exception:
                        db.rollback()
                        job.status = "Reintentando" if job.retry_count < job.max_retries else "Fallido"
                        job.last_error = "Error de recuperación; consulte los registros del servicio"
                        db.commit()
                        if job.status == "Reintentando":
                            await asyncio.sleep(min(2 ** (job.retry_count - 1), 4))
                if job.status != "Completado":
                    self._transition_status(db, proposal, ProposalStatus.EN_REVISION, "MS1_error_max_reintentos")
                    db.commit()
                    return {"status": "ERROR_MS1"}
            abstract_fp = next((f for f in proposal.field_proposals if f.field_name == "dc.description.abstract"), None)
            abstract = (abstract_fp.original_dspace_value or abstract_fp.final_value or abstract_fp.proposed_value) if abstract_fp else None
            if not classify_with_ai or not item.title or not abstract or len(abstract.strip()) < 50:
                self._transition_status(db, proposal, ProposalStatus.EN_REVISION, "Sin_datos_revision_manual")
                db.commit()
                return {"status": "EN_REVISION"}
            job = self._stage_job(db, proposal, "Clasificacion")
            while job.retry_count < job.max_retries:
                job.status = "En_Progreso"
                job.retry_count += 1
                db.commit()
                try:
                    res = await self.ms2.classify(item_id=pid, title=item.title, abstract=abstract, keywords=None)
                    if any(str(res.get(k) or "").startswith("Error en inferencia") for k in ("ocde_reasoning", "ods_reasoning")):
                        raise RuntimeError("Error de inferencia")
                    upsert_field_proposal(db, proposal, "resultado_clasificacion", proposed_value={
                        "is_info_sufficient": res.get("is_info_sufficient"), "ods_reasoning": res.get("ods_reasoning"),
                        "ods_aplicables": bool(res.get("ods_categories") or res.get("area_ods"))}, source="MS2")
                    for scheme, key in (("OCDE", "ocde"), ("ODS", "ods")):
                        vals = res.get(key + "_categories") or res.get("area_" + key)
                        original = next((f.original_dspace_value for f in proposal.field_proposals if f.field_name == "area_" + key), None)
                        if vals and not _normalize_field_value(original):
                            upsert_item_categories(db, pid, scheme, vals, origin="LLM")
                    job.status = "Completado"
                    job.last_error = None
                    self._transition_status(db, proposal, ProposalStatus.EN_REVISION, "MS2_clasificado")
                    db.commit()
                    return {"status": "EN_REVISION"}
                except Exception:
                    db.rollback()
                    job.status = "Reintentando" if job.retry_count < job.max_retries else "Fallido"
                    job.last_error = "Error de clasificación"
                    db.commit()
                    if job.status == "Reintentando":
                        await asyncio.sleep(min(2 ** (job.retry_count - 1), 4))
            self._transition_status(db, proposal, ProposalStatus.EN_REVISION, "MS2_error_max_reintentos")
            db.commit()
            return {"status": "ERROR_MS2"}
        finally:
            if conn is not None:
                if locked:
                    from sqlalchemy import text
                    try:
                        conn.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": key})
                    finally:
                        conn.close()
                else:
                    conn.close()
            with _PIPELINE_LOCK:
                _PIPELINE_ACTIVE.discard(pid)

    def _stage_job(self, db, prop, stage):
        job = db.query(Job).filter_by(id_proposal=prop.id, stage=stage, source=None).order_by(Job.created_at.desc()).first()
        if job is None or job.status == "Completado":
            job = Job(id_proposal=prop.id, stage=stage, status="Pendiente")
            db.add(job)
        db.flush()
        job.status = "En_Progreso" if job.retry_count < job.max_retries else "Fallido"
        db.commit()
        return job

    # -------------------------------------------------------------------------
    # 4. CURADURÍA HUMANA Y REVALIDACIÓN DE CONCURRENCIA
    # -------------------------------------------------------------------------
    def _enqueue_audit_outbox(
        self,
        db: Session,
        user_id: Optional[Any],
        proposal_id: uuid.UUID,
        action: str,
        previous_value: Optional[Dict[str, Any]] = None,
        new_value: Optional[Dict[str, Any]] = None,
        rejection_reason: Optional[str] = None,
        field_proposal_id: Optional[uuid.UUID] = None,
    ) -> OutboxEvent:
        ev_id = uuid.uuid4()
        ev = OutboxEvent(
            event_id=ev_id,
            event_type="AUDIT_LOG",
            status="Pendiente",
            payload={
                "event_id": str(ev_id),
                "user_id": str(user_id) if user_id else None,
                "proposal_id": str(proposal_id),
                "field_proposal_id": str(field_proposal_id) if field_proposal_id else None,
                "item_id": str(proposal_id),
                "action": action,
                "previous_value": previous_value,
                "new_value": new_value,
                "rejection_reason": rejection_reason,
            },
        )
        db.add(ev)
        return ev

    async def process_outbox_events(self, db: Session, limit: int = 50) -> Dict[str, int]:
        """Publica eventos Outbox pendientes hacia MS3 usando event_id idempotente."""
        pending = (
            db.query(OutboxEvent)
            .filter(OutboxEvent.event_type == "AUDIT_LOG", OutboxEvent.status.in_(["Pendiente", "Fallido"]))
            .order_by(OutboxEvent.retry_count.asc(), OutboxEvent.created_at.asc())
            .with_for_update(skip_locked=True)
            .limit(limit)
            .all()
        )
        sent = 0
        failed = 0
        for ev in pending:
            p = ev.payload or {}
            try:
                await self.ms3.record_audit(
                    user_id=p.get("user_id"),
                    proposal_id=p.get("proposal_id"),
                    field_proposal_id=p.get("field_proposal_id"),
                    item_id=p.get("item_id"),
                    action=p.get("action", "Acción"),
                    previous_value=p.get("previous_value"),
                    new_value=p.get("new_value"),
                    rejection_reason=p.get("rejection_reason"),
                    event_id=str(ev.event_id),
                )
                ev.status = "Enviado"
                ev.processed_at = datetime.utcnow()
                ev.last_error = None
                sent += 1
            except Exception as exc:
                ev.retry_count += 1
                ev.last_error = "Entrega pendiente; se reintentará"
                ev.status = "Pendiente"
                failed += 1
        if pending:
            db.commit()
        return {"sent": sent, "failed": failed}

    async def apply_curation(
        self,
        db: Session,
        item: EnrichmentProposal,
        user_id: uuid.UUID,
        decision: str,
        edited_fields: Optional[Dict[str, Any]] = None,
        rejection_reason: Optional[str] = None,
        dspace_live_last_modified: Optional[datetime] = None,
        dspace_live_fields: Optional[Dict[str, Optional[str]]] = None,
    ) -> Dict[str, Any]:
        item = lock_proposal(db, item)
        if decision == "Rechazar" and edited_fields:
            raise InvalidStateTransitionError("El rechazo no admite ediciones.")
        if decision == "Rechazar":
            require_state(item, ProposalStatus.COINCIDENCIA_DUDOSA, ProposalStatus.EN_REVISION, ProposalStatus.APROBADA)
        elif decision in ("Aprobar", "Editar", "Guardar"):
            require_state(item, ProposalStatus.EN_REVISION)
        else:
            raise InvalidStateTransitionError("Decisión de curaduría desconocida.")
        if edited_fields and set(edited_fields) - {"dc.identifier.doi", "dc.description.abstract", "dc.subject", "dc.rights.accessRights", "dc.rights.uri", "dc.description.sponsorship", "area_ocde", "area_ods"}:
            raise InvalidStateTransitionError("Campo no editable por curaduría.")
        dspace_item = item.dspace_item
        # All HTTP approval/edit paths supply fresh DSpace fields; internal unit tests may
        # omit them. Never trust live metadata sent by a browser.
        if decision != "Rechazar" and dspace_live_fields is not None:
            for name in (edited_fields or {}):
                if _normalize_field_value(dspace_live_fields.get(name)):
                    raise InvalidStateTransitionError("No se puede editar un campo ya presente en DSpace.")

        # Validate every requested edit before any mutation, including related rows.
        from fastapi import HTTPException
        current_fields = {fp.field_name: fp for fp in item.field_proposals}
        validated_categories = {}
        for name, value in (edited_fields or {}).items():
            fp = current_fields.get(name)
            if fp and (fp.field_status in ("Invalidado", "Cargado", "Rechazado") or _normalize_field_value(fp.original_dspace_value)):
                raise InvalidStateTransitionError("Campo no editable: ya existe, fue invalidado o cargado.")
            if name in ("area_ocde", "area_ods"):
                # Only codes from the same catalogs the LLM uses. Empty list means abstention.
                codes = value if isinstance(value, list) else [x.strip() for x in value.split("||") if x.strip()] if isinstance(value, str) else None
                if codes is None or len(codes) > 2 or any(not isinstance(c, str) or not c.strip() for c in codes) or len(set(codes)) != len(codes):
                    raise HTTPException(422, "Seleccione hasta dos códigos diferentes por clasificación.")
                scheme = "OCDE" if name == "area_ocde" else "ODS"
                if codes:
                    try:
                        catalog = {r["code"]: r["name"] for r in await self.ms2.get_categories(scheme)}
                    except Exception:
                        raise HTTPException(503, "Catálogo de clasificación no disponible; vuelva a intentar.")
                    if any(code not in catalog for code in codes):
                        raise HTTPException(422, "Código de clasificación fuera del catálogo oficial del sistema.")
                    validated_categories[name] = [(code, catalog[code]) for code in codes]
                else:
                    validated_categories[name] = []
            elif not isinstance(value, (str, list)) or (isinstance(value, list) and any(not isinstance(v, str) for v in value)):
                raise HTTPException(422, "Formato de metadato no válido.")
            elif name not in ("dc.subject", "dc.description.sponsorship") and not isinstance(value, str):
                raise HTTPException(422, "El campo requiere un valor de texto.")
        previous_categories = get_proposal_categories_by_scheme(db, item)
        previous_funding = " || ".join(f.funding_agency for f in item.fundings if f.funding_agency)
        prev_data = self._get_field_map(item)
        prev_by_field = {
            fp.field_name: (fp.final_value if fp.final_value is not None else fp.proposed_value)
            for fp in (item.field_proposals or [])
        }

        for name, scheme in (("area_ocde", "OCDE"), ("area_ods", "ODS")):
            if not _normalize_field_value(prev_by_field.get(name)) and previous_categories[scheme]:
                prev_by_field[name] = " || ".join(previous_categories[scheme])
        if not _normalize_field_value(prev_by_field.get("dc.description.sponsorship")) and previous_funding:
            prev_by_field["dc.description.sponsorship"] = previous_funding
        prev_data.update({name: value for name, value in prev_by_field.items() if value is not None})

        if decision == "Rechazar":
            self._transition_status(db, item, ProposalStatus.RECHAZADA, "Decision_rechazo")
            for pf in (item.fundings or []):
                pf.is_approved = False
            for ic in (item.categories or []):
                ic.is_approved = False
            if item.field_proposals:
                for fp in item.field_proposals:
                    fp.field_status = "Rechazado"
                    self._enqueue_audit_outbox(
                        db,
                        user_id=user_id,
                        proposal_id=item.id,
                        field_proposal_id=fp.id,
                        action="Rechazar",
                        previous_value={"field": fp.field_name, "value": prev_by_field.get(fp.field_name)},
                        rejection_reason=rejection_reason,
                    )
            self._enqueue_audit_outbox(
                db,
                user_id=user_id,
                proposal_id=item.id,
                field_proposal_id=None,
                action="Rechazar",
                previous_value=prev_data,
                rejection_reason=rejection_reason,
            )
            db.commit()
            await self.process_outbox_events(db)
            return {"result": "RECHAZADA"}

        edited_fp_names = set()
        if edited_fields:
            for f_name, new_val in edited_fields.items():
                edited_fp_names.add(f_name)
                fp = current_fields.get(f_name)
                if f_name == "dc.description.sponsorship":
                    agencies = new_val if isinstance(new_val, list) else [x.strip() for x in new_val.replace("||", ",").split(",") if x.strip()]
                    agencies = list(dict.fromkeys(a.strip() for a in agencies if a.strip()))
                    if any(len(a) > 255 for a in agencies):
                        raise HTTPException(422, "Nombre de financiador demasiado extenso.")
                    previous = {f.funding_agency: f for f in item.fundings}
                    for old in list(item.fundings):
                        if old.funding_agency not in agencies:
                            db.delete(old)
                    for ag in agencies:
                        if ag not in previous:
                            db.add(ProposalFunding(id_proposal=item.id, funding_agency=ag,
                                source="Curador", is_approved=False, is_edited_by_curator=True))
                    val_str = " || ".join(agencies)
                    db.flush()
                    db.expire(item, ["fundings"])
                elif f_name in validated_categories:
                    scheme = "OCDE" if f_name == "area_ocde" else "ODS"
                    rows = validated_categories[f_name]
                    for assignment in list(item.categories):
                        cat = db.get(CategoryCatalog, assignment.id_category)
                        if cat and cat.scheme == scheme:
                            db.delete(assignment)
                    db.flush()
                    db.expire(item, ["categories"])
                    # No confidence attributed to a human selection; canonical labels are server-owned.
                    upsert_item_categories(db, item.id, scheme,
                        [{"code": code, "name": name} for code, name in rows], origin="Curador")
                    val_str = " || ".join(f"{code} {name}" for code, name in rows)
                    db.flush()
                    db.expire(item, ["categories"])
                else:
                    val_str = " || ".join(x.strip() for x in new_val if x.strip()) if isinstance(new_val, list) else new_val.strip()
                if fp:
                    if fp.proposed_value is None and prev_by_field.get(f_name) is not None:
                        fp.proposed_value = prev_by_field[f_name]
                    fp.final_value = val_str
                    fp.is_edited_by_curator = True
                    fp.field_status = "Editado"
                else:
                    db.add(FieldProposal(id_proposal=item.id, field_name=f_name,
                        proposed_value=prev_by_field.get(f_name), final_value=val_str,
                        source="LLM" if f_name in validated_categories and prev_by_field.get(f_name) else "Curador",
                        field_status="Editado", is_edited_by_curator=True))

        db.flush()
        db.refresh(item)

        if decision == "Guardar":
            for fp in item.field_proposals:
                if fp.field_name in edited_fp_names:
                    self._enqueue_audit_outbox(db, user_id, item.id, "Editar",
                        {"field": fp.field_name, "value": prev_by_field.get(fp.field_name)},
                        {"field": fp.field_name, "value": fp.final_value}, field_proposal_id=fp.id)
            self._enqueue_audit_outbox(db, user_id, item.id, "Editar", prev_data, self._get_field_map(item))
            db.commit()
            await self.process_outbox_events(db)
            return {"result": "EDITADA"}

        for pf in (item.fundings or []):
            pf.is_approved = True
        for ic in (item.categories or []):
            ic.is_approved = True

        for fp in (item.field_proposals or []):
            if fp.field_status == "Pendiente":
                fp.field_status = "Aprobado"

        # Materialization precedes reconciliation so funding and controlled categories
        # are checked against live DSpace too.
        self.materialize_export_fields(db, item)
        db.flush()
        db.refresh(item)
        if dspace_live_fields is not None:
            invalidated = []
            rec = reconcile_proposal_with_dspace(db, item, dspace_live_last_modified, dspace_live_fields,
                on_field_invalidated=lambda fp, live_v: invalidated.append((fp, live_v)))
            for fp, live_v in invalidated:
                self._enqueue_audit_outbox(db, user_id, item.id, "Invalidar",
                    {"field": fp.field_name, "original": fp.original_dspace_value},
                    {"field": fp.field_name, "live_dspace_value": live_v}, field_proposal_id=fp.id)
            if rec["status"] == "INVALIDATED_ALL":
                db.commit()
                return {"result": "INVALIDADA"}
        elif dspace_live_last_modified is not None:
            rec = reconcile_proposal_with_dspace(db, item, dspace_live_last_modified)
            if rec["status"] == "INVALIDATED_ALL":
                db.commit()
                return {"result": "INVALIDADA"}
        if len(self.csv_row(item)) <= 1:
            db.rollback()
            raise InvalidStateTransitionError("No hay metadatos nuevos exportables para aprobar.")

        self._transition_status(db, item, ProposalStatus.APROBADA, "Decision_aprobacion")
        new_data = self._get_field_map(item)
        if item.field_proposals:
            for fp in item.field_proposals:
                fp_action = "Editar" if (fp.field_name in edited_fp_names or fp.is_edited_by_curator) else "Aprobar"
                self._enqueue_audit_outbox(
                    db,
                    user_id=user_id,
                    proposal_id=item.id,
                    field_proposal_id=fp.id,
                    action=fp_action,
                    previous_value={"field": fp.field_name, "value": prev_by_field.get(fp.field_name)},
                    new_value={"field": fp.field_name, "value": fp.final_value if fp.final_value is not None else fp.proposed_value},
                )
        self._enqueue_audit_outbox(
            db,
            user_id=user_id,
            proposal_id=item.id,
            field_proposal_id=None,
            action="Editar" if edited_fields else "Aprobar",
            previous_value=prev_data,
            new_value=new_data,
        )
        db.commit()
        await self.process_outbox_events(db)
        return {"result": "APROBADA"}

    apply_curator_decision = apply_curation

    # -------------------------------------------------------------------------
    # 5. EXPORTACIÓN CSV EN DOS PASOS Y AGRUPACIÓN POR SUBCONJUNTO (CERO CELDAS VACÍAS)
    # -------------------------------------------------------------------------
    def materialize_export_fields(self, db, prop):
        """Una representación canónica verificable por cada campo normalizado."""
        cats = get_proposal_categories_by_scheme(db, prop, approved_only=True)
        values = {"area_ocde": cats["OCDE"], "area_ods": cats["ODS"],
                  "dc.description.sponsorship": list(dict.fromkeys(f.funding_agency for f in prop.fundings if f.is_approved and f.funding_agency))}
        for name, vals in values.items():
            existing = next((f for f in prop.field_proposals if f.field_name == name), None)
            if vals and (existing is None or (existing.field_status in ("Pendiente", "Aprobado") and not _normalize_field_value(existing.final_value or existing.proposed_value))):
                upsert_field_proposal(db, prop, name, proposed_value=" || ".join(vals), field_status="Aprobado")

    def csv_row(self, prop):
        row = {"id": prop.dspace_item.uuid_dspace}
        for fp in prop.field_proposals:
            if fp.field_name not in DSPACE_RECONCILABLE_FIELDS or fp.field_status not in ("Aprobado", "Editado"):
                continue
            # El enriquecimiento agrega datos faltantes; nunca sobrescribe campos originales.
            if _normalize_field_value(fp.original_dspace_value):
                continue
            val = fp.final_value if fp.final_value is not None else fp.proposed_value
            if not _normalize_field_value(val):
                continue
            if fp.field_name in {"dc.subject", "cris.concept", "area_ocde", "area_ods", "dc.description.sponsorship"}:
                if fp.field_name == "dc.subject" and fp.rule_applied != "palabras_clave_por_valor" and isinstance(val, str) and ", " in val and "||" not in val and not val.startswith("["):
                    val = " || ".join(x.strip() for x in val.split(", ") if x.strip())
                elif isinstance(val, str) and "||" in val:
                    val = " || ".join(x.strip() for x in val.split("||") if x.strip())
                elif isinstance(val, str) and val.startswith("["):
                    try:
                        val = " || ".join(str(x).strip() for x in _json.loads(val) if str(x).strip())
                    except (ValueError, TypeError):
                        pass
            key = {"area_ocde": OCDE_DSPACE_FIELD, "area_ods": ODS_DSPACE_FIELD}.get(fp.field_name, fp.field_name)
            row[key] = str(val).strip()
        return row

    def _group_csv(self, db, proposals, *, export=False, user_id=None):
        batches = defaultdict(list)
        for prop in proposals:
            self.materialize_export_fields(db, prop)
            row = self.csv_row(prop)
            if len(row) > 1:
                batches[tuple(sorted(row))].append((prop, row))
        result = []
        for cols, entries in batches.items():
            filename = f"batch_{datetime.utcnow():%Y%m%d_%H%M%S}_{uuid.uuid4().hex[:10]}.csv"
            buf = io.StringIO()
            writer = csv.DictWriter(buf, fieldnames=cols, quoting=csv.QUOTE_ALL)
            writer.writeheader()
            for prop, row in entries:
                writer.writerow(row)
                if export:
                    require_state(prop, ProposalStatus.APROBADA)
                    self._transition_status(db, prop, ProposalStatus.EXPORTADA, "Exportacion_CSV")
                    prop.csv_expires_at = datetime.utcnow() + timedelta(days=CSV_EXPIRATION_DAYS)
                    db.add(DSpaceSyncLog(id_proposal=prop.id, batch_filename=filename, sync_type="Export_CSV", http_status_code=200))
            if export and user_id:
                for prop, _ in entries:
                    self._enqueue_audit_outbox(db, user_id, prop.id, "Exportar", new_value={"archivo": filename, "total_exportados": len(entries)})
            result.append({"batch_filename": filename, "columns": list(cols), "total_rows": len(entries),
                           "proposal_ids": [str(p.id) for p, _ in entries], "csv_content": buf.getvalue()})
        return result

    def export_csv_zero_empty_cells(self, db, dspace_live_checker=None, user_id=None):
        expire_stale_exported_proposals(db, dspace_live_checker=dspace_live_checker)
        proposals = db.query(EnrichmentProposal).join(Status).filter(Status.name == ProposalStatus.APROBADA).all()
        valid = []
        for prop in proposals:
            prop = lock_proposal(db, prop)
            if not prop.is_active or prop.status.name != ProposalStatus.APROBADA:
                continue
            self.materialize_export_fields(db, prop)
            if dspace_live_checker:
                live_mod, live_fields = parse_dspace_live_result(dspace_live_checker(prop.dspace_item.uuid_dspace))
                if live_fields is None and live_mod is None:
                    raise InvalidStateTransitionError("No hay comprobación vigente de DSpace.")
                rec = reconcile_proposal_with_dspace(db, prop, live_mod, live_fields)
                if rec["status"] == "INVALIDATED_ALL":
                    continue
            valid.append(prop)
        result = self._group_csv(db, valid, export=True, user_id=user_id)
        db.commit()
        return result

    export_approved_proposals_csv = export_csv_zero_empty_cells

    def pre_import_check_batch(self, db, batch_filename, dspace_live_checker=None):
        logs = db.query(DSpaceSyncLog).filter_by(batch_filename=batch_filename, sync_type="Export_CSV").all()
        if not logs:
            return {"error": "Lote no encontrado"}
        if not dspace_live_checker:
            raise InvalidStateTransitionError("Se requiere comprobación vigente de DSpace.")
        valid, results = [], []
        for log in logs:
            prop = db.query(EnrichmentProposal).filter_by(id=log.id_proposal).one()
            prop = lock_proposal(db, prop)
            latest = db.query(DSpaceSyncLog).filter_by(id_proposal=prop.id, sync_type="Export_CSV").order_by(DSpaceSyncLog.synced_at.desc()).first()
            if prop.status.name != ProposalStatus.EXPORTADA or not prop.csv_expires_at or prop.csv_expires_at <= datetime.utcnow() or latest.batch_filename != batch_filename:
                results.append({"proposal_id": str(prop.id), "status": "LOTE_NO_VIGENTE"})
                continue
            self.materialize_export_fields(db, prop)
            live_mod, fields = parse_dspace_live_result(dspace_live_checker(prop.dspace_item.uuid_dspace))
            if fields is None:
                raise InvalidStateTransitionError("No hay comprobación vigente de DSpace.")
            rec = reconcile_proposal_with_dspace(db, prop, live_mod, fields)
            results.append({"proposal_id": str(prop.id), **rec})
            db.add(DSpaceSyncLog(id_proposal=prop.id, batch_filename=batch_filename, sync_type="Verification", http_status_code=200, details_json=rec))
            if prop.status.name in (ProposalStatus.EXPORTADA, ProposalStatus.APROBADA) and len(self.csv_row(prop)) > 1:
                if prop.status.name == ProposalStatus.EXPORTADA:
                    self._transition_status(db, prop, ProposalStatus.APROBADA, "Reemision_CSV")
                valid.append(prop)
        # Every clean file gets a new persisted batch and supersedes the previous file.
        clean = self._group_csv(db, valid, export=True)
        db.commit()
        return {"batch_filename": batch_filename, "checked_proposals": len(logs), "regenerated": True,
                "results": results, "clean_batches": clean}

    def mark_as_loaded(
        self,
        db: Session,
        item_id: uuid.UUID,
        http_status_code: int = 200,
        dspace_live_last_modified: Optional[datetime] = None,
        dspace_live_fields: Optional[Dict[str, Optional[str]]] = None,
        expected_batch: Optional[str] = None,
    ) -> Dict[str, Any]:
        proposal = db.query(EnrichmentProposal).filter(EnrichmentProposal.id == item_id).first()
        if not proposal:
            return {"error": "Propuesta no encontrada"}

        proposal = lock_proposal(db, proposal)
        require_state(proposal, ProposalStatus.EXPORTADA)
        if expected_batch:
            latest = db.query(DSpaceSyncLog).filter_by(id_proposal=proposal.id, sync_type="Export_CSV").order_by(DSpaceSyncLog.synced_at.desc()).first()
            if not latest or latest.batch_filename != expected_batch:
                raise InvalidStateTransitionError("El lote ya no está vigente.")
        if dspace_live_fields is None:
            raise InvalidStateTransitionError("No se puede cerrar sin comprobar los valores reales de DSpace.")
        self.materialize_export_fields(db, proposal)
        rec = reconcile_proposal_with_dspace(db, proposal, dspace_live_last_modified, dspace_live_fields)
        db.add(DSpaceSyncLog(id_proposal=proposal.id, sync_type="Verification",
                            http_status_code=200, details_json=rec))
        db.commit()
        return {"result": proposal.status.name.upper(), "reconciliation": rec, "item_id": str(proposal.id)}

    def mark_as_closed(self, db, item_id, **kwargs):
        return self.mark_as_loaded(db, item_id, **kwargs)
