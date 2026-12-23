import csv
import io
import json as _json
import uuid
import logging
from datetime import datetime, timedelta
from typing import Dict, Any, List, Optional, Tuple, Callable
from collections import defaultdict
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from models import (
    DSpaceItem, EnrichmentProposal, ProposalStatusHistory,
    Status, ProposalStatus, FieldProposal, ProposalFunding,
    ItemCategory, Job, DSpaceSyncLog, OutboxEvent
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
    get_proposal_categories_by_scheme, get_or_create_status, require_state, lock_proposal, InvalidStateTransitionError, upsert_field_proposal,
)

logger = logging.getLogger(__name__)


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
        self._transition_status(db, proposal, ProposalStatus.EN_RECUPERACION, "Despacho_RabbitMQ_MS1")
        source_jobs: Dict[str, str] = {}
        primary_job_id = uuid.uuid4()
        for idx, src_name in enumerate(self.ACTIVE_RETRIEVAL_SOURCES):
            j_id = primary_job_id if idx == 0 else uuid.uuid4()
            job = Job(id=j_id, id_proposal=proposal.id, stage="Recuperacion", source=src_name, status="En_Progreso")
            db.add(job)
            source_jobs[src_name] = str(j_id)
        db.commit()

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
        published = publish_event("dspace.retrieval.requests", payload)
        if not published:
            logger.warning(f"No se pudo despachar por RabbitMQ para propuesta {proposal.id}, fallback a sincrono.")
        return published

    def handle_retrieval_response(self, db: Session, payload: Dict[str, Any]) -> None:
        prop_id_raw = payload.get("proposal_id") or payload.get("item_id")
        if not prop_id_raw:
            return

        prop_id = uuid.UUID(prop_id_raw) if isinstance(prop_id_raw, str) else prop_id_raw
        proposal = db.query(EnrichmentProposal).filter(EnrichmentProposal.id == prop_id).first()
        if not proposal:
            logger.warning(f"[MS4] Propuesta {prop_id} no encontrada para respuesta de recuperación.")
            return

        jobs = (
            db.query(Job)
            .filter(Job.id_proposal == proposal.id, Job.stage == "Recuperacion")
            .order_by(Job.created_at.desc())
            .all()
        )
        job = jobs[0] if jobs else None
        query_statuses = payload.get("query_statuses") or {}
        for j in jobs:
            if j.source and j.source in query_statuses:
                st_q = query_statuses[j.source]
                if st_q in ("exitosa", "sin_datos"):
                    j.status = "Completado"
                elif st_q == "fallida":
                    j.retry_count += 1
                    j.status = "Reintentando" if j.retry_count < j.max_retries else "Fallido"
                    j.last_error = payload.get("error", f"Falla en fuente {j.source}")

        outcome = payload.get("outcome")
        consolidated = payload.get("consolidated") or {}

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
                    j.status = "Reintentando" if j.retry_count < j.max_retries else "Fallido"
                    j.last_error = payload.get("error", f"Resultado {outcome}")
            if not job or job.retry_count >= job.max_retries:
                self._transition_status(db, proposal, ProposalStatus.EN_REVISION, f"MS1_{outcome}")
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
        val_str = ", ".join(str(x) for x in value) if isinstance(value, list) else str(value)
        if not val_str.strip():
            return

        existing = (
            db.query(FieldProposal)
            .filter(FieldProposal.id_proposal == proposal_id, FieldProposal.field_name == field_name)
            .first()
        )
        if existing:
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
            proposal.dspace_item.doi = consolidated["doi"]

        orig_map = original_fields or {}
        fields_to_save = [
            ("dc.description.abstract", consolidated.get("abstract"), consolidated.get("abstract_source") or "MS1", "prioridad_abstract"),
            ("dc.subject", consolidated.get("author_keywords"), "Fuentes combinadas", "palabras_clave_autor"),
            ("cris.concept", consolidated.get("automated_concepts"), "OpenAlex", "conceptos_algoritmicos"),
            ("dc.rights.accessRights", consolidated.get("oa_status"), "Unpaywall", "open_access_estandar"),
            ("dc.rights.uri", consolidated.get("license"), "Unpaywall", "licencia_estandar"),
            ("oaire.version", consolidated.get("version_type"), "OpenAlex/Unpaywall", "version_manuscrito"),
        ]
        for f_name, val, src, rule in fields_to_save:
            self._upsert_field_proposal(
                db, proposal.id, f_name, val, src, rule,
                original_dspace_value=orig_map.get(f_name),
            )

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
                        source=str(consolidated.get("funding_source") or "Crossref/OpenAlex")[:100],
                    ))
        elif consolidated.get("funding_agency"):
            db.add(ProposalFunding(
                id_proposal=proposal.id,
                funding_agency=str(consolidated["funding_agency"])[:255],
                funding_id=str(consolidated.get("funding_id"))[:100] if consolidated.get("funding_id") else None,
                funding_grant_number=str(consolidated.get("funding_grant_number"))[:100] if consolidated.get("funding_grant_number") else None,
                source=str(consolidated.get("funding_source") or "Crossref/OpenAlex")[:100],
            ))
        db.commit()

    # -------------------------------------------------------------------------
    # 3. PIPELINE COMPLETO SÍNCRONO / ORQUESTADO
    # -------------------------------------------------------------------------
    async def run_pipeline_for_item(self, db: Session, proposal: EnrichmentProposal) -> Dict[str, Any]:
        job = Job(id_proposal=proposal.id, stage="Recuperacion", status="En_Progreso")
        db.add(job)
        db.commit()

        dspace_item = proposal.dspace_item
        exclusions = self._collect_reprocess_exclusions(db, dspace_item, current_proposal_id=proposal.id)
        alt_titles_ms1, author_ms1, year_ms1 = self._extract_disambiguation_context(proposal)
        try:
            res_ms1 = await self.ms1.retrieve(
                item_id=proposal.id,
                doi=dspace_item.doi if dspace_item else None,
                title=dspace_item.title if dspace_item else None,
                excluded_dois=exclusions["excluded_dois"] or None,
                excluded_titles=exclusions["excluded_titles"] or None,
                excluded_sources=exclusions["excluded_sources"] or None,
                alternative_titles=alt_titles_ms1 or None,
                author=author_ms1,
                year=year_ms1,
            )
            outcome = res_ms1.get("outcome")
            consolidated = res_ms1.get("consolidated", {})

            if outcome == "COINCIDENCIA_DUDOSA":
                if consolidated:
                    self._apply_consolidated_metadata(db, proposal, consolidated)
                self._transition_status(db, proposal, ProposalStatus.COINCIDENCIA_DUDOSA, "MS1_coincidencia_dudosa")
                job.status = "Completado"
                job.last_error = "Coincidencia dudosa: pendiente de validación humana"
                db.commit()
                return {"status": "COINCIDENCIA_DUDOSA"}

            if outcome in ["DESCARTADA", "SIN_DATOS"]:
                job.status = "Fallido"
                self._transition_status(db, proposal, ProposalStatus.EN_REVISION, f"MS1_{outcome}")
                db.commit()
                return {"status": outcome}

            self._apply_consolidated_metadata(db, proposal, consolidated)
            job.status = "Completado"
            self._transition_status(db, proposal, ProposalStatus.EN_CLASIFICACION, "MS1_consolidado")
            db.commit()
        except Exception as e:
            job.retry_count += 1
            job.status = "Reintentando" if job.retry_count < job.max_retries else "Fallido"
            job.last_error = str(e)
            if job.retry_count >= job.max_retries:
                self._transition_status(db, proposal, ProposalStatus.EN_REVISION, "MS1_error_max_reintentos")
            db.commit()
            return {"status": "ERROR_MS1", "error": str(e)}

        job_cls = Job(id_proposal=proposal.id, stage="Clasificacion", status="En_Progreso")
        db.add(job_cls)
        db.commit()

        field_map = self._get_field_map(proposal)
        try:
            res_ms2 = await self.ms2.classify(
                item_id=proposal.id,
                title=dspace_item.title if dspace_item else None,
                abstract=field_map.get("dc.description.abstract"),
                keywords=field_map.get("dc.subject"),
            )
            ocde_raw = res_ms2.get("ocde_categories") or res_ms2.get("area_ocde")
            if ocde_raw:
                upsert_item_categories(db, proposal.id, "OCDE", ocde_raw, origin="LLM")
            ods_raw = res_ms2.get("ods_categories") or res_ms2.get("area_ods")
            if ods_raw:
                upsert_item_categories(db, proposal.id, "ODS", ods_raw, origin="LLM")

            job_cls.status = "Completado"
            self._transition_status(db, proposal, ProposalStatus.EN_REVISION, "MS2_clasificado")
            db.commit()
            return {"status": "EN_REVISION"}
        except Exception as e:
            job_cls.retry_count += 1
            job_cls.status = "Reintentando" if job_cls.retry_count < job_cls.max_retries else "Fallido"
            job_cls.last_error = str(e)
            if job_cls.retry_count >= job_cls.max_retries:
                self._transition_status(db, proposal, ProposalStatus.EN_REVISION, "MS2_error_max_reintentos")
            db.commit()
            return {"status": "ERROR_MS2", "error": str(e)}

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
            .filter(OutboxEvent.status.in_(["Pendiente", "Fallido"]))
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
        edited_fields: Optional[Dict[str, str]] = None,
        rejection_reason: Optional[str] = None,
        dspace_live_last_modified: Optional[datetime] = None,
        dspace_live_fields: Optional[Dict[str, Optional[str]]] = None,
    ) -> Dict[str, Any]:
        item = lock_proposal(db, item)
        if decision == "Rechazar":
            require_state(item, ProposalStatus.COINCIDENCIA_DUDOSA, ProposalStatus.EN_REVISION, ProposalStatus.APROBADA)
        elif decision in ("Aprobar", "Editar", "Guardar"):
            require_state(item, ProposalStatus.EN_REVISION)
        else:
            raise InvalidStateTransitionError("Decisión de curaduría desconocida.")
        if edited_fields and set(edited_fields) - {"dc.identifier.doi", "dc.description.abstract", "dc.subject", "dc.rights.accessRights", "dc.rights.uri", "dc.description.sponsorship"}:
            raise InvalidStateTransitionError("Campo no editable por curaduría.")
        dspace_item = item.dspace_item
        if dspace_live_last_modified and dspace_item and dspace_item.last_modified_dspace:
            if dspace_live_last_modified != dspace_item.last_modified_dspace:
                invalidated_events: List[Tuple[FieldProposal, Optional[str]]] = []
                rec_res = reconcile_proposal_with_dspace(
                    db,
                    item,
                    dspace_live_last_modified,
                    live_fields=dspace_live_fields,
                    on_field_invalidated=lambda fp, live_v: invalidated_events.append((fp, live_v)),
                )
                for fp, live_v in invalidated_events:
                    self._enqueue_audit_outbox(
                        db,
                        user_id=user_id,
                        proposal_id=item.id,
                        field_proposal_id=fp.id,
                        action="Invalidar",
                        previous_value={"field": fp.field_name, "original": fp.original_dspace_value},
                        new_value={"field": fp.field_name, "live_dspace_value": live_v},
                        rejection_reason="Campo modificado externamente en DSpace-CRIS antes de finalizar curaduría.",
                    )
                if rec_res["status"] == "INVALIDATED_ALL":
                    if not invalidated_events:
                        self._enqueue_audit_outbox(
                            db,
                            user_id=user_id,
                            proposal_id=item.id,
                            action="Invalidar",
                            rejection_reason="Registro modificado en DSpace antes de finalizar curaduría.",
                        )
                    db.commit()
                    await self.process_outbox_events(db)
                    return {"result": "INVALIDADA", "message": "Registro invalidado por modificación en DSpace."}
                db.commit()

        prev_data = self._get_field_map(item)
        prev_by_field = {
            fp.field_name: (fp.final_value if fp.final_value is not None else fp.proposed_value)
            for fp in (item.field_proposals or [])
        }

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
            return {"result": "RECHAZADA"}

        edited_fp_names = set()
        if edited_fields:
            for f_name, new_val in edited_fields.items():
                if f_name in ("dc.description.sponsorship", "fuente_financiamiento"):
                    db.query(ProposalFunding).filter(ProposalFunding.id_proposal == item.id).delete(synchronize_session=False)
                    agencies = new_val if isinstance(new_val, list) else [x.strip() for x in str(new_val or "").replace("||", ",").split(",") if x.strip()]
                    for ag in agencies:
                        db.add(ProposalFunding(
                            id_proposal=item.id,
                            funding_agency=str(ag)[:255],
                            source="Curador",
                            is_approved=True,
                            is_edited_by_curator=True,
                        ))
                    continue
                if f_name in ("area_ocde", "area_ods"):
                    scheme = "OCDE" if f_name == "area_ocde" else "ODS"
                    vals = new_val if isinstance(new_val, list) else [x.strip() for x in str(new_val or "").replace("||", ",").split(",") if x.strip()]
                    upsert_item_categories(db, item.id, scheme, vals, origin="Curador")
                    continue

                edited_fp_names.add(f_name)
                val_str = " || ".join(str(x) for x in new_val) if isinstance(new_val, list) else (str(new_val).strip() if new_val is not None else "")
                fp = (
                    db.query(FieldProposal)
                    .filter(FieldProposal.id_proposal == item.id, FieldProposal.field_name == f_name)
                    .first()
                )
                if fp:
                    fp.final_value = val_str
                    fp.is_edited_by_curator = True
                    fp.field_status = "Editado"
                else:
                    db.add(FieldProposal(
                        id_proposal=item.id,
                        field_name=f_name,
                        proposed_value=val_str,
                        final_value=val_str,
                        source="Curador",
                        field_status="Editado",
                        is_edited_by_curator=True,
                    ))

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
            return {"result": "EDITADA"}

        for pf in (item.fundings or []):
            pf.is_approved = True
        for ic in (item.categories or []):
            ic.is_approved = True

        for fp in (item.field_proposals or []):
            if fp.field_status == "Pendiente":
                fp.field_status = "Aprobado"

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
        return {"result": "APROBADA"}

    apply_curator_decision = apply_curation

    # -------------------------------------------------------------------------
    # 5. EXPORTACIÓN CSV EN DOS PASOS Y AGRUPACIÓN POR SUBCONJUNTO (CERO CELDAS VACÍAS)
    # -------------------------------------------------------------------------
    def export_csv_zero_empty_cells(
        self,
        db: Session,
        dspace_live_checker: Optional[Callable[[str], Optional[datetime]]] = None,
        user_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        expire_stale_exported_proposals(db, dspace_live_checker=dspace_live_checker)
        st_aprobada = self.get_status_by_name(db, ProposalStatus.APROBADA)
        proposals = db.query(EnrichmentProposal).filter(EnrichmentProposal.id_status == st_aprobada.id).all()
        if not proposals:
            return []

        valid_proposals: List[EnrichmentProposal] = []
        for prop in proposals:
            dspace_item = prop.dspace_item
            if dspace_live_checker and dspace_item:
                live_modified, live_fields = parse_dspace_live_result(dspace_live_checker(dspace_item.uuid_dspace))
                rec_res = reconcile_proposal_with_dspace(db, prop, live_modified, live_fields=live_fields)
                if rec_res["status"] == "INVALIDATED_ALL":
                    db.add(DSpaceSyncLog(
                        id_proposal=prop.id,
                        sync_type="Verification",
                        http_status_code=409,
                        details_json={"reason": "Invalidated_External_Change", **rec_res},
                    ))
                    db.commit()
                    continue
                if rec_res["status"] == "PARTIAL_INVALIDATED":
                    db.add(DSpaceSyncLog(
                        id_proposal=prop.id,
                        sync_type="Verification",
                        http_status_code=200,
                        details_json={"reason": "Partial_Field_Invalidation", **rec_res},
                    ))
                    db.commit()
            valid_proposals.append(prop)

        if not valid_proposals:
            return []

        MULTIVALUE_CSV_FIELDS = {
            "dc.subject",
            "cris.concept",
        }
        INTERNAL_EXCLUDED_FIELDS = {
            "tipo_recurso",
            "tipo_falencia",
            "metadatos_recuperados",
            "dc.description.sponsorship",
            "area_ocde",
            "area_ods",
        }

        def _format_csv_val(field_name: str, raw_val: Any) -> str:
            if raw_val is None:
                return ""
            s = str(raw_val).strip()
            if not s or s in ("[]", "null", "None"):
                return ""
            if field_name in MULTIVALUE_CSV_FIELDS:
                if s.startswith("["):
                    try:
                        parsed = _json.loads(s)
                        if isinstance(parsed, list):
                            items = []
                            for x in parsed:
                                if isinstance(x, dict):
                                    lbl = x.get("codigo_disciplina") or x.get("numero_ods") or x.get("nombre_disciplina") or x.get("nombre_ods") or str(x)
                                    items.append(str(lbl).strip())
                                elif str(x).strip():
                                    items.append(str(x).strip())
                            return " || ".join(items)
                    except Exception:
                        pass
                if " || " in s:
                    return " || ".join(p.strip() for p in s.split("||") if p.strip())
                if ", " in s:
                    return " || ".join(p.strip() for p in s.split(",") if p.strip())
            return s

        batches = defaultdict(list)
        for prop in valid_proposals:
            dspace_uuid = prop.dspace_item.uuid_dspace if prop.dspace_item else str(prop.id)
            row: Dict[str, str] = {"id": dspace_uuid}
            for fp in prop.field_proposals:
                if fp.field_status in ("Rechazado", "Invalidado") or fp.field_name in INTERNAL_EXCLUDED_FIELDS:
                    continue
                val = fp.final_value if fp.final_value is not None else fp.proposed_value
                formatted = _format_csv_val(fp.field_name, val)
                if formatted:
                    row[fp.field_name] = formatted

            # Serializar entidades normalizadas aprobadas (ProposalFunding e ItemCategory) con delimitador ' || '
            if prop.fundings:
                agencies = []
                for f in prop.fundings:
                    if getattr(f, "is_approved", False) and f.funding_agency and f.funding_agency.strip() and f.funding_agency.strip() not in agencies:
                        agencies.append(f.funding_agency.strip())
                if agencies:
                    row["dc.description.sponsorship"] = " || ".join(agencies)

            cats_approved = get_proposal_categories_by_scheme(db, prop, approved_only=True)
            if cats_approved["OCDE"]:
                row["area_ocde"] = " || ".join(cats_approved["OCDE"])
            if cats_approved["ODS"]:
                row["area_ods"] = " || ".join(cats_approved["ODS"])

            if len(row) <= 1:
                continue

            cols = tuple(sorted(row.keys()))
            batches[cols].append((prop, row))

        stamp = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
        out_batches = []
        for idx, (cols, item_rows) in enumerate(batches.items(), start=1):
            batch_filename = f"batch_{stamp}_{idx}.csv"
            buf = io.StringIO()
            writer = csv.DictWriter(buf, fieldnames=list(cols), quoting=csv.QUOTE_ALL)
            writer.writeheader()

            for prop, row in item_rows:
                assert all(row.get(c) for c in cols), f"Error de gobierno: Celda vacía detectada en lote para propuesta {prop.id}"
                writer.writerow(row)
                self._transition_status(db, prop, ProposalStatus.EXPORTADA, "Exportacion_CSV")
                prop.csv_expires_at = datetime.utcnow() + timedelta(days=CSV_EXPIRATION_DAYS)
                db.add(DSpaceSyncLog(
                    id_proposal=prop.id,
                    batch_filename=batch_filename,
                    sync_type="Export_CSV",
                    http_status_code=200,
                ))

            if user_id:
                from services.audit_outbox import enqueue_audit
                enqueue_audit(db, user_id=user_id, action="Exportar", new_value={"archivo": batch_filename, "total_exportados": len(item_rows)})
            db.commit()
            out_batches.append({
                "batch_filename": batch_filename,
                "columns": list(cols),
                "total_rows": len(item_rows),
                "csv_content": buf.getvalue(),
            })

        return out_batches

    export_approved_proposals_csv = export_csv_zero_empty_cells

    def pre_import_check_batch(
        self,
        db: Session,
        batch_filename: str,
        dspace_live_checker: Optional[Callable[[str], Any]] = None,
    ) -> Dict[str, Any]:
        """
        Verificación previa a la carga por el Administrador:
        Ejecuta reconcile_proposal_with_dspace sobre las propuestas del lote indicado
        y regenera un CSV limpio excluyendo campos invalidados en el intertanto.
        """
        logs = (
            db.query(DSpaceSyncLog)
            .filter(
                DSpaceSyncLog.batch_filename == batch_filename,
                DSpaceSyncLog.sync_type == "Export_CSV",
            )
            .all()
        )
        if not logs:
            return {"error": f"Lote '{batch_filename}' no encontrado"}

        proposal_ids = list(dict.fromkeys(l.id_proposal for l in logs))
        proposals = db.query(EnrichmentProposal).filter(EnrichmentProposal.id.in_(proposal_ids)).all()

        results = []
        valid_proposals: List[EnrichmentProposal] = []
        regenerated_needed = False

        for prop in proposals:
            dspace_item = prop.dspace_item
            rec_res = {"status": "UNCHANGED", "invalidated_fields": [], "loaded_fields": []}
            if dspace_live_checker and dspace_item:
                live_mod, live_fields = parse_dspace_live_result(dspace_live_checker(dspace_item.uuid_dspace))
                rec_res = reconcile_proposal_with_dspace(db, prop, live_mod, live_fields=live_fields)
                if rec_res["invalidated_fields"] or rec_res["status"] in ("INVALIDATED_ALL", "PARTIAL_INVALIDATED"):
                    regenerated_needed = True
                    db.add(DSpaceSyncLog(
                        id_proposal=prop.id,
                        batch_filename=batch_filename,
                        sync_type="Verification",
                        http_status_code=409 if rec_res["status"] == "INVALIDATED_ALL" else 200,
                        details_json={"event": "Pre_Import_Check", **rec_res},
                    ))
            results.append({
                "proposal_id": str(prop.id),
                "uuid_dspace": dspace_item.uuid_dspace if dspace_item else None,
                "status": prop.status.name if prop.status else None,
                **rec_res,
            })
            if rec_res["status"] not in ("INVALIDATED_ALL", "CLOSED_VERIFIED"):
                valid_proposals.append(prop)

        db.commit()

        # Regenerar CSV limpio con los campos válidos restantes
        clean_batches = defaultdict(list)
        for prop in valid_proposals:
            dspace_uuid = prop.dspace_item.uuid_dspace if prop.dspace_item else str(prop.id)
            row: Dict[str, str] = {"id": dspace_uuid}
            for fp in prop.field_proposals:
                if fp.field_status in ("Rechazado", "Invalidado", "Cargado"):
                    continue
                if fp.field_name in {"tipo_recurso", "tipo_falencia", "metadatos_recuperados"}:
                    continue
                val = fp.final_value if fp.final_value is not None else fp.proposed_value
                if val and str(val).strip():
                    s = str(val).strip()
                    if fp.field_name in {"dc.subject", "dc.description.sponsorship", "cris.concept", "area_ocde", "area_ods"} and ", " in s and " || " not in s:
                        s = " || ".join(p.strip() for p in s.split(",") if p.strip())
                    row[fp.field_name] = s
            if "dc.description.sponsorship" not in row and prop.fundings:
                agencies = list(dict.fromkeys(f.funding_agency.strip() for f in prop.fundings if f.funding_agency and f.funding_agency.strip()))
                if agencies:
                    row["dc.description.sponsorship"] = " || ".join(agencies)
            if len(row) > 1:
                clean_batches[tuple(sorted(row.keys()))].append(row)

        regenerated_csvs = []
        for cols, rows_list in clean_batches.items():
            buf = io.StringIO()
            writer = csv.DictWriter(buf, fieldnames=list(cols), quoting=csv.QUOTE_ALL)
            writer.writeheader()
            for r in rows_list:
                writer.writerow(r)
            regenerated_csvs.append({
                "columns": list(cols),
                "total_rows": len(rows_list),
                "csv_content": buf.getvalue(),
            })

        return {
            "batch_filename": batch_filename,
            "checked_proposals": len(proposals),
            "regenerated": regenerated_needed,
            "results": results,
            "clean_batches": regenerated_csvs,
        }

    # -------------------------------------------------------------------------
    # 6. VERIFICACIÓN Y CIERRE DEL CICLO
    # -------------------------------------------------------------------------
    def mark_as_loaded(
        self,
        db: Session,
        item_id: uuid.UUID,
        http_status_code: int = 200,
        dspace_live_last_modified: Optional[datetime] = None,
        dspace_live_fields: Optional[Dict[str, Optional[str]]] = None,
    ) -> Dict[str, Any]:
        proposal = db.query(EnrichmentProposal).filter(EnrichmentProposal.id == item_id).first()
        if not proposal:
            return {"error": "Propuesta no encontrada"}

        if dspace_live_fields is not None:
            rec_res = reconcile_proposal_with_dspace(
                db,
                proposal,
                dspace_live_last_modified or datetime.utcnow(),
                live_fields=dspace_live_fields,
            )
            db.add(DSpaceSyncLog(
                id_proposal=proposal.id,
                sync_type="Verification",
                http_status_code=409 if rec_res["status"] == "INVALIDATED_ALL" else http_status_code,
                details_json={"event": "DSpace_Reconciliation", **rec_res},
            ))
            db.commit()
            return {
                "result": proposal.status.name.upper() if proposal.status else "EXPORTADA",
                "reconciliation": rec_res,
                "item_id": str(proposal.id),
            }

        for fp in proposal.field_proposals:
            if fp.field_status in ("Aprobado", "Editado"):
                fp.field_status = "Cargado"

        db.add(DSpaceSyncLog(
            id_proposal=proposal.id,
            sync_type="Verification",
            http_status_code=http_status_code,
            details_json={"event": "DSpace_Import_Verified"},
        ))
        self._transition_status(db, proposal, ProposalStatus.CERRADA, "Verificacion_DSpace_exitosa")
        proposal.csv_expires_at = None
        db.commit()
        return {"result": "CERRADA", "item_id": str(proposal.id)}

    def mark_as_closed(self, db: Session, item_id: uuid.UUID) -> Dict[str, Any]:
        proposal = db.query(EnrichmentProposal).filter(EnrichmentProposal.id == item_id).first()
        if not proposal:
            return {"error": "Propuesta no encontrada"}

        self._transition_status(db, proposal, ProposalStatus.CERRADA, "Cierre_manual")
        db.add(DSpaceSyncLog(
            id_proposal=proposal.id,
            sync_type="Verification",
            http_status_code=200,
            details_json={"event": "Cycle_Closed"},
        ))
        db.commit()
        return {"result": "CERRADA", "item_id": str(proposal.id)}
