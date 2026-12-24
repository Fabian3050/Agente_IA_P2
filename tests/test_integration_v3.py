"""
Suite de Pruebas Automáticas de Integración - Esquema v4
Cubre los escenarios críticos de orquestación, concurrencia, exportación CSV, RBAC y ciclo de vida:
1. test_double_detection: Idempotencia temprana (omisión si propuesta activa en En_revision, Aprobada, Exportada, etc.).
2. test_external_change_invalidation: Invalidación en dos pasos si el registro cambia externamente en DSpace.
3. test_csv_zero_empty_cells: Garantía de CERO celdas vacías en exportación CSV masiva por agrupación de columnas.
4. test_partial_source_failure: Construcción con fuentes exitosas y aislamiento de fallas.
5. test_max_retries_exhaustion: Derivación a 'En_revision' con error en Job al agotar reintentos.
6. test_rbac_permissions_isolation: Rechazo / permiso denegado para roles sin facultades de curaduría.
7. test_full_lifecycle_loaded_and_closed: Cobertura completa de verificación/cierre en DSpaceSyncLog y FieldProposal.
8. test_detect_missing_batch: Detección y creación en En_recuperacion.
"""

import os
import sys
import unittest
import asyncio
from unittest.mock import patch, AsyncMock
import uuid
import csv
import io
from datetime import datetime, timedelta
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from tests.test_utils import create_sqlite_test_engine, import_service_module

Base = import_service_module("ms4_orchestrator", "common.database").Base
_ms4_models = import_service_module("ms4_orchestrator", "models")
Status = _ms4_models.Status
ProposalStatus = _ms4_models.ProposalStatus
DSpaceItem = _ms4_models.DSpaceItem
EnrichmentProposal = _ms4_models.EnrichmentProposal
FieldProposal = _ms4_models.FieldProposal
Job = _ms4_models.Job
DSpaceSyncLog = _ms4_models.DSpaceSyncLog
seed_statuses = import_service_module("ms4_orchestrator", "services.seed_service").seed_statuses
MS4Orchestrator = import_service_module("ms4_orchestrator", "services.orchestrator_service").MS4Orchestrator

_ms3_models = import_service_module("ms3_auth", "models")
User, Role, AuditLog = _ms3_models.User, _ms3_models.Role, _ms3_models.AuditLog
MS3AuditWorker = import_service_module("ms3_auth", "services.audit_service").MS3AuditWorker

_ms1_models = import_service_module("ms1_retrieval", "models")
ExternalAPISource = _ms1_models.ExternalAPISource


class TestIntegrationV3(unittest.TestCase):

    def setUp(self):
        self.engine = create_sqlite_test_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        Base.metadata.create_all(bind=self.engine)
        self.db = TestingSessionLocal()

        seed_statuses(self.db)

        for r_name in ["Admin", "Curador_VRIIC", "Academico"]:
            if not self.db.query(Role).filter(Role.name == r_name).first():
                self.db.add(Role(name=r_name, description=f"Rol {r_name}"))
        self.db.commit()

        for s_name in ["Crossref", "OpenAlex", "Unpaywall", "Europe PMC", "Semantic Scholar"]:
            if not self.db.query(ExternalAPISource).filter(ExternalAPISource.name == s_name).first():
                self.db.add(ExternalAPISource(name=s_name, base_url="", is_active=True))
        self.db.commit()

        self.orchestrator = MS4Orchestrator()
        self.audit_worker = MS3AuditWorker()

    def tearDown(self):
        self.db.close()
        Base.metadata.drop_all(bind=self.engine)

    def _create_proposal(self, uuid_dspace, status_name, doi=None, title=None, last_modified_dspace=None, proposal_number=1):
        st = self.orchestrator.get_status_by_name(self.db, status_name)
        ds_item = DSpaceItem(
            uuid_dspace=uuid_dspace,
            doi=doi,
            title=title,
            last_modified_dspace=last_modified_dspace,
        )
        self.db.add(ds_item)
        self.db.flush()
        prop = EnrichmentProposal(
            id_dspace_item=ds_item.id,
            id_status=st.id,
            proposal_number=proposal_number,
            is_active=status_name not in ProposalStatus.TERMINAL_STATES,
        )
        self.db.add(prop)
        self.db.flush()
        return ds_item, prop

    def test_fin_retry_exhausted_keeps_old_job(self):
        _, prop = self._create_proposal("fin-retry", ProposalStatus.EN_REVISION, title="Retry paper")
        old = Job(id_proposal=prop.id, stage="Recuperacion", status="Fallido", retry_count=3)
        self.db.add(old)
        self.db.commit()
        mod = import_service_module("ms4_orchestrator", "api.dspace_router")
        result = mod.requeue_item(str(prop.id), db=self.db, claims={"sub": str(uuid.uuid4())})
        self.assertEqual(result["estado"], "PENDIENTE")
        new = self.orchestrator._stage_job(self.db, prop, "Recuperacion")
        self.assertNotEqual(new.id, old.id)
        self.assertEqual(new.retry_count, 0)
        self.assertEqual(old.retry_count, 3)
        self.assertEqual(old.status, "Fallido")

    def test_fin_approval_requires_new_exportable_field(self):
        _, prop = self._create_proposal("fin-empty", ProposalStatus.EN_REVISION)
        self.db.add(FieldProposal(id_proposal=prop.id, field_name="dc.description.abstract",
                                  original_dspace_value="Original", proposed_value="Original"))
        self.db.commit()
        with self.assertRaises(ValueError):
            asyncio.run(self.orchestrator.apply_curation(self.db, prop, uuid.uuid4(), "Aprobar",
                                                        dspace_live_fields={"dc.description.abstract": ["Original"]}))
        self.assertEqual(prop.status.name, ProposalStatus.EN_REVISION)

    def test_fin_approval_live_conflict_invalidates(self):
        _, prop = self._create_proposal("fin-conflict", ProposalStatus.EN_REVISION)
        self.db.add(FieldProposal(id_proposal=prop.id, field_name="dc.subject", proposed_value="Propuesto"))
        self.db.commit()
        result = asyncio.run(self.orchestrator.apply_curation(self.db, prop, uuid.uuid4(), "Aprobar",
                                                            dspace_live_fields={"dc.subject": ["Externo"]}))
        self.assertEqual(result["result"], "INVALIDADA")
        self.assertEqual(prop.field_proposals[0].field_status, "Invalidado")

    def test_fin_recheck_previously_loaded_field(self):
        _, prop = self._create_proposal("fin-removed", ProposalStatus.EXPORTADA)
        self.db.add_all([
            FieldProposal(id_proposal=prop.id, field_name="dc.description.abstract",
                          final_value="Anterior", field_status="Cargado"),
            FieldProposal(id_proposal=prop.id, field_name="dc.subject",
                          final_value="Nuevo", field_status="Aprobado")])
        self.db.commit()
        result = self.orchestrator.mark_as_loaded(self.db, prop.id, dspace_live_fields={
            "dc.description.abstract": [], "dc.subject": ["Nuevo"]})
        self.assertNotEqual(result["result"], "CERRADA")

    def test_fin_outbox_retry_same_job_and_stale_response(self):
        _, prop = self._create_proposal("fin-broker", ProposalStatus.DETECTADA)
        self.db.commit()
        mod = import_service_module("ms4_orchestrator", "services.orchestrator_service")
        with patch.object(mod, "publish_event", return_value=False) as pub:
            self.assertFalse(self.orchestrator.dispatch_retrieval_async(self.db, prop))
        original = pub.call_args.args[1]
        ev = self.db.query(_ms4_models.OutboxEvent).filter_by(event_type="RETRIEVAL_REQUEST").one()
        ev.processed_at = datetime.utcnow() - timedelta(minutes=6)
        self.db.commit()
        with patch.object(mod, "publish_event", return_value=True) as pub:
            MS4Orchestrator().recover_retrieval_dispatches(self.db)
        self.assertEqual(pub.call_args.args[1]["job_id"], original["job_id"])
        self.orchestrator.handle_retrieval_response(self.db, {"proposal_id": str(prop.id), "job_id": str(uuid.uuid4()), "outcome": "ALTA_COINCIDENCIA"})
        self.assertEqual(prop.status.name, ProposalStatus.EN_RECUPERACION)
        self.orchestrator.handle_retrieval_response(self.db, {**original, "outcome": "ALTA_COINCIDENCIA", "consolidated": {"abstract": "Recuperado"}})
        self.assertEqual(prop.status.name, ProposalStatus.EN_CLASIFICACION)
        self.orchestrator.handle_retrieval_response(self.db, {**original, "outcome": "COINCIDENCIA_DUDOSA"})
        self.assertEqual(prop.status.name, ProposalStatus.EN_CLASIFICACION)

    def test_fin_verify_large_batch_continues_after_individual_failure(self):
        # More than the former UI limit: each original log is checked server-side.
        st = self.orchestrator.get_status_by_name(self.db, ProposalStatus.EXPORTADA)
        items = [DSpaceItem(id=uuid.uuid4(), uuid_dspace=str(uuid.uuid4())) for _ in range(1001)]
        proposals = [EnrichmentProposal(id=uuid.uuid4(), id_dspace_item=item.id,
                     id_status=st.id, is_active=True, proposal_number=1) for item in items]
        self.db.add_all(items)
        self.db.flush()
        self.db.add_all(proposals)
        self.db.flush()
        self.db.add_all([DSpaceSyncLog(id_proposal=prop.id, batch_filename="batch_large.csv",
                                       sync_type="Export_CSV") for prop in proposals])
        self.db.commit()
        ms4 = import_service_module("ms4_orchestrator", "main")
        svc = import_service_module("ms4_orchestrator", "services.dspace_service")
        def verify(db, pid, **kwargs):
            if pid == proposals[0].id:
                raise RuntimeError("simulated unavailable item")
            return {"result": "CERRADA"}
        with patch.object(svc, "live_export_checker", new_callable=AsyncMock,
                          return_value=lambda uid: {"fields": {}}), \
             patch.object(ms4.orchestrator, "mark_as_loaded", side_effect=verify) as mock_verify:
            result = asyncio.run(ms4.verify_batch("batch_large.csv", self.db))
        self.assertEqual(mock_verify.call_count, 1001)
        self.assertEqual(result["total"], 1001)
        self.assertEqual(result["closed"], 1000)
        self.assertEqual(sum(r["result"] == "ERROR_VERIFICACION" for r in result["results"]), 1)

    def test_fin_state_event_matrix(self):
        pa = import_service_module("ms4_orchestrator", "services.proposal_adapter")
        for origin in ProposalStatus.ALL:
            for event, targets in pa.EVENT_TARGETS.items():
                for target in targets:
                    allowed = (origin not in ProposalStatus.TERMINAL_STATES and
                               origin in pa._EVENT_ORIGINS.get(event, set()) and
                               (target == origin or target in pa.ALLOWED_TRANSITIONS[origin]))
                    with self.subTest(origin=origin, event=event, target=target):
                        _, prop = self._create_proposal(str(uuid.uuid4()), origin)
                        if allowed:
                            pa.transition_proposal(self.db, prop, target, event)
                            self.assertEqual(prop.status.name, target)
                        else:
                            with self.assertRaises(pa.InvalidStateTransitionError):
                                pa.transition_proposal(self.db, prop, target, event)
                        self.db.rollback()

    def test_fin_completeness_union_excludes_rejected_fields(self):
        _, prop = self._create_proposal("fin-completeness", ProposalStatus.EN_REVISION)
        self.db.add_all([
            FieldProposal(id_proposal=prop.id, field_name="dc.subject", original_dspace_value="Original"),
            FieldProposal(id_proposal=prop.id, field_name="dc.description.abstract", final_value="Nuevo"),
            FieldProposal(id_proposal=prop.id, field_name="area_ocde", final_value="Invalidada", field_status="Invalidado")])
        self.db.commit()
        mod = import_service_module("ms4_orchestrator", "api.dspace_router")
        self.assertEqual(mod.calculate_record_completitud(prop), (33, 17))

    def test_double_detection(self):
        ds_item, prop = self._create_proposal(
            uuid_dspace="uuid-item-001",
            status_name=ProposalStatus.EN_REVISION,
            doi="10.1000/182",
            title="Articulo en revision",
        )
        self.db.commit()

        res_item, message = self.orchestrator.handle_detection(
            db=self.db,
            uuid_dspace="uuid-item-001",
            doi="10.1000/182",
            title="Articulo en revision"
        )

        self.assertIsNone(res_item)
        self.assertIn("OMITIDO_IDEMPOTENCIA", message)

        prop_refreshed = self.db.query(EnrichmentProposal).filter(EnrichmentProposal.id == prop.id).first()
        self.assertEqual(prop_refreshed.status.name, ProposalStatus.EN_REVISION)

    def test_external_change_invalidation(self):
        fecha_aprobacion = datetime.utcnow() - timedelta(hours=2)
        _, prop = self._create_proposal(
            uuid_dspace="uuid-item-002",
            status_name=ProposalStatus.APROBADA,
            doi="10.1000/changed",
            title="Artículo con cambios externos",
            last_modified_dspace=fecha_aprobacion,
        )
        self.db.add(FieldProposal(
            id_proposal=prop.id,
            field_name="dc.description.abstract",
            proposed_value="Resumen aprobado por curador",
            final_value="Resumen aprobado por curador",
            field_status="Aprobado",
        ))
        self.db.commit()

        fecha_cambio_dspace = datetime.utcnow()
        dspace_live_checker = lambda uuid_dsp: fecha_cambio_dspace

        batches = self.orchestrator.export_csv_zero_empty_cells(
            db=self.db,
            dspace_live_checker=dspace_live_checker
        )

        self.assertEqual(len(batches), 0)
        self.db.refresh(prop)
        self.assertEqual(prop.status.name, ProposalStatus.INVALIDADA)
        self.assertFalse(prop.is_active)

    def test_consolidation_rejected_record_preserves_data(self):
        _, prop = self._create_proposal("uuid-con-rej", ProposalStatus.EN_REVISION)
        self.db.add(FieldProposal(id_proposal=prop.id, field_name="dc.subject", proposed_value="Candidato", source="Crossref"))
        self.db.commit()
        with patch.object(self.orchestrator.ms3, "record_audit", new_callable=AsyncMock):
            asyncio.run(self.orchestrator.apply_curation(self.db, prop, uuid.uuid4(), "Rechazar", rejection_reason="No corresponde"))
        self.assertEqual(prop.field_proposals[0].proposed_value, "Candidato")
        self.assertEqual(prop.field_proposals[0].field_status, "Rechazado")
        self.assertFalse(prop.is_active)
        with self.assertRaises(ValueError):
            asyncio.run(self.orchestrator.apply_curation(self.db, prop, uuid.uuid4(), "Aprobar"))

    def test_consolidation_never_export_original_or_pending(self):
        _, prop = self._create_proposal("uuid-con-no-overwrite", ProposalStatus.APROBADA)
        self.db.add_all([
            FieldProposal(id_proposal=prop.id, field_name="dc.description.abstract", original_dspace_value="Original",
                          final_value="Nuevo", field_status="Aprobado"),
            FieldProposal(id_proposal=prop.id, field_name="dc.subject", final_value="Pendiente", field_status="Pendiente"),
            FieldProposal(id_proposal=prop.id, field_name="dc.rights.uri", final_value="cc-by", field_status="Aprobado"),
        ])
        self.db.commit()
        batches = self.orchestrator.export_csv_zero_empty_cells(self.db, lambda uid: {"fields": {"dc.description.abstract": ["Original"]}})
        self.assertEqual(batches[0]["columns"], ["dc.rights.uri", "id"])
        with self.assertRaises(ValueError):
            self.orchestrator.mark_as_loaded(self.db, prop.id)
        result = self.orchestrator.mark_as_loaded(self.db, prop.id, dspace_live_fields={"dc.rights.uri": ["cc-by"], "dc.description.abstract": ["Original"]})
        self.assertIn(result["result"], ("CERRADA", "EXPORTADA"))

    def test_csv_zero_empty_cells(self):
        fecha_mod = datetime.utcnow()

        _, prop1 = self._create_proposal("uuid-csv-001", ProposalStatus.APROBADA, title="Doc 1", last_modified_dspace=fecha_mod)
        self.db.add(FieldProposal(id_proposal=prop1.id, field_name="dc.description.abstract", proposed_value="Abstract 1", final_value="Abstract 1", field_status="Aprobado"))
        self.db.add(FieldProposal(id_proposal=prop1.id, field_name="dc.subject", proposed_value="IA, CRIS", final_value="IA, CRIS", field_status="Aprobado"))

        _, prop2 = self._create_proposal("uuid-csv-002", ProposalStatus.APROBADA, title="Doc 2", last_modified_dspace=fecha_mod)
        self.db.add(FieldProposal(id_proposal=prop2.id, field_name="dc.description.abstract", proposed_value="Abstract 2", final_value="Abstract 2", field_status="Aprobado"))
        self.db.add(FieldProposal(id_proposal=prop2.id, field_name="dc.subject", proposed_value="Robotics, Vision", final_value="Robotics, Vision", field_status="Aprobado"))

        _, prop3 = self._create_proposal("uuid-csv-003", ProposalStatus.APROBADA, title="Doc 3", last_modified_dspace=fecha_mod)
        self.db.add(FieldProposal(id_proposal=prop3.id, field_name="dc.description.abstract", proposed_value="Abstract 3", final_value="Abstract 3", field_status="Aprobado"))
        self.db.add(FieldProposal(id_proposal=prop3.id, field_name="dc.subject", proposed_value="Energy, Solar", final_value="Energy, Solar", field_status="Aprobado"))
        self.db.add(_ms4_models.ProposalFunding(
            id_proposal=prop3.id,
            funding_agency="ANID",
            source="Crossref",
            is_approved=True,
        ))

        self.db.commit()

        batches = self.orchestrator.export_csv_zero_empty_cells(
            db=self.db,
            dspace_live_checker=lambda uid: fecha_mod
        )

        self.assertEqual(len(batches), 2)

        for b in batches:
            reader = csv.DictReader(io.StringIO(b["csv_content"]))
            for row in reader:
                for col in b["columns"]:
                    val = row.get(col)
                    self.assertTrue(val is not None and len(str(val).strip()) > 0, f"Celda vacía en columna '{col}'")

        self.db.refresh(prop1)
        self.db.refresh(prop2)
        self.db.refresh(prop3)
        self.assertEqual(prop1.status.name, ProposalStatus.EXPORTADA)
        self.assertEqual(prop2.status.name, ProposalStatus.EXPORTADA)
        self.assertEqual(prop3.status.name, ProposalStatus.EXPORTADA)
        self.assertIsNotNone(prop1.csv_expires_at)

    def test_partial_source_failure(self):
        ds_item, prop = self._create_proposal(
            uuid_dspace="uuid-partial-001",
            status_name=ProposalStatus.EN_RECUPERACION,
            doi="10.1016/j.robot.2024.104661",
            title="Adaptive robotics",
        )
        self.db.commit()

        consolidated = {
            "doi": ds_item.doi,
            "abstract": "Abstract recuperado desde Crossref con éxito",
            "abstract_source": "Crossref",
            "author_keywords": "Robotics, Control",
            "funding_agency": "Fondecyt"
        }

        self.orchestrator._apply_consolidated_metadata(self.db, prop, consolidated)
        self.orchestrator._transition_status(self.db, prop, ProposalStatus.EN_CLASIFICACION, "MS1_consolidado")
        self.db.commit()

        self.db.refresh(prop)
        self.assertEqual(prop.status.name, ProposalStatus.EN_CLASIFICACION)
        self.assertGreater(len(prop.field_proposals), 0)
        self.assertGreater(len(prop.fundings), 0)

    def test_max_retries_exhaustion(self):
        _, prop = self._create_proposal(
            uuid_dspace="uuid-retry-001",
            status_name=ProposalStatus.EN_RECUPERACION,
            doi="10.1000/fail",
            title="Paper con fallas de red",
        )
        self.db.commit()

        job = Job(
            id_proposal=prop.id,
            stage="Recuperacion",
            status="Fallido",
            retry_count=3,
            max_retries=3,
            last_error="Conexión agotada tras 3 reintentos (timeout persistente)"
        )
        self.db.add(job)
        self.orchestrator._transition_status(self.db, prop, ProposalStatus.EN_REVISION, "Max_reintentos")
        self.db.commit()

        self.db.refresh(prop)
        self.assertEqual(prop.status.name, ProposalStatus.EN_REVISION)
        self.assertEqual(job.retry_count, 3)

    def test_rbac_permissions_isolation(self):
        role_academico = self.db.query(Role).filter(Role.name == "Academico").first()
        role_curador = self.db.query(Role).filter(Role.name == "Curador_VRIIC").first()

        user_academico = User(
            id_role=role_academico.id,
            name="Profesor",
            last_name="Investigador",
            email="academico@usach.cl"
        )
        user_curador = User(
            id_role=role_curador.id,
            name="Curador",
            last_name="VRIIC",
            email="curador@usach.cl"
        )
        self.db.add_all([user_academico, user_curador])
        self.db.commit()

        can_academico_curate = self.audit_worker.verify_permission(self.db, user_academico.id, "Curador_VRIIC")
        can_curador_curate = self.audit_worker.verify_permission(self.db, user_curador.id, "Curador_VRIIC")

        self.assertFalse(can_academico_curate)
        self.assertTrue(can_curador_curate)

    def test_full_lifecycle_loaded_and_closed(self):
        _, prop = self._create_proposal(
            uuid_dspace="uuid-cycle-001",
            status_name=ProposalStatus.EXPORTADA,
            doi="10.1000/cycle",
            title="Ciclo completo",
        )
        self.db.add(FieldProposal(
            id_proposal=prop.id,
            field_name="dc.description.abstract",
            proposed_value="Resumen verificado",
            final_value="Resumen verificado",
            field_status="Aprobado",
        ))
        self.db.commit()

        with self.assertRaises(ValueError):
            self.orchestrator.mark_as_loaded(self.db, prop.id)
        res_loaded = self.orchestrator.mark_as_loaded(self.db, prop.id, dspace_live_fields={"dc.description.abstract": "Resumen verificado"})
        self.assertEqual(res_loaded.get("result"), "CERRADA")
        self.db.refresh(prop)
        self.assertEqual(prop.status.name, ProposalStatus.CERRADA)
        self.assertFalse(prop.is_active)
        self.assertEqual(prop.field_proposals[0].field_status, "Cargado")
        self.assertGreaterEqual(len(prop.sync_logs), 1)

    def test_detect_missing_batch(self):
        prop, msg = self.orchestrator.handle_detection(
            self.db,
            uuid_dspace="uuid-test-detect-missing-1",
            doi="10.1000/missing-1",
            title="Artículo Faltante 1"
        )
        self.assertIsNotNone(prop)
        self.assertEqual(prop.status.name, ProposalStatus.EN_RECUPERACION)
        self.assertIn("CREADA_Y_EN_RECUPERACION", msg)

    def test_invalid_state_transition_raises(self):
        _pa = import_service_module("ms4_orchestrator", "services.proposal_adapter")
        _, prop = self._create_proposal("uuid-illegal-001", ProposalStatus.CERRADA, title="Cerrada")
        self.db.commit()
        with self.assertRaises(_pa.InvalidStateTransitionError):
            _pa.transition_proposal(self.db, prop, ProposalStatus.DETECTADA, "Intento_ilegal")

    def test_coincidencia_dudosa_stops_for_curator(self):
        _, prop = self._create_proposal("uuid-dubious-001", ProposalStatus.EN_RECUPERACION, title="Ambigua")
        self.db.commit()
        mod = import_service_module("ms4_orchestrator", "services.orchestrator_service")
        with patch.object(mod, "publish_event", return_value=True) as pub:
            self.orchestrator.dispatch_retrieval_async(self.db, prop)
        payload = pub.call_args.args[1]
        self.orchestrator.handle_retrieval_response(self.db, {
            "item_id": str(prop.id), "job_id": payload["job_id"],
            "outcome": "COINCIDENCIA_DUDOSA",
            "consolidated": {},
        })
        self.db.refresh(prop)
        self.assertEqual(prop.status.name, ProposalStatus.COINCIDENCIA_DUDOSA)

    def test_invalidada_maps_to_invalidado_ui(self):
        _pa = import_service_module("ms4_orchestrator", "services.proposal_adapter")
        _, prop = self._create_proposal("uuid-inv-ui-001", ProposalStatus.INVALIDADA, title="Invalidada")
        self.db.commit()
        self.assertEqual(_pa.v4_to_ui_estado(prop), "INVALIDADO")

    def test_reconcile_unrelated_dspace_edit_preserves_curation(self):
        t0 = datetime.utcnow() - timedelta(hours=3)
        t1 = datetime.utcnow() - timedelta(hours=1)
        _, prop = self._create_proposal(
            "uuid-rec-unrelated", ProposalStatus.APROBADA, title="Titulo con errata", last_modified_dspace=t0
        )
        self.db.add(FieldProposal(
            id_proposal=prop.id,
            field_name="dc.description.abstract",
            original_dspace_value=None,
            proposed_value="Abstract recuperado",
            final_value="Abstract recuperado",
            field_status="Aprobado",
        ))
        self.db.commit()

        batches = self.orchestrator.export_csv_zero_empty_cells(
            self.db,
            dspace_live_checker=lambda uid: (t1, {"dc.description.abstract": None}),
        )
        self.assertEqual(len(batches), 1)
        self.db.refresh(prop)
        self.assertEqual(prop.status.name, ProposalStatus.EXPORTADA)
        self.assertEqual(prop.field_proposals[0].field_status, "Aprobado")

    def test_reconcile_partial_field_conflict_invalidates_only_changed_field(self):
        t0 = datetime.utcnow() - timedelta(hours=3)
        t1 = datetime.utcnow() - timedelta(hours=1)
        _, prop = self._create_proposal(
            "uuid-rec-partial", ProposalStatus.APROBADA, title="Paper parcial", last_modified_dspace=t0
        )
        fp_abs = FieldProposal(
            id_proposal=prop.id,
            field_name="dc.description.abstract",
            original_dspace_value="",
            proposed_value="Abstract IA",
            final_value="Abstract IA",
            field_status="Aprobado",
        )
        fp_kw = FieldProposal(
            id_proposal=prop.id,
            field_name="dc.subject",
            original_dspace_value=None,
            proposed_value="IA, CRIS",
            final_value="IA, CRIS",
            field_status="Aprobado",
        )
        self.db.add_all([fp_abs, fp_kw])
        self.db.commit()

        batches = self.orchestrator.export_csv_zero_empty_cells(
            self.db,
            dspace_live_checker=lambda uid: (t1, {
                "dc.description.abstract": "Abstract escrito manualmente en DSpace",
                "dc.subject": None,
            }),
        )
        self.assertEqual(len(batches), 1)
        self.assertEqual(batches[0]["columns"], ["dc.subject", "id"])
        self.db.refresh(fp_abs)
        self.db.refresh(fp_kw)
        self.assertEqual(fp_abs.field_status, "Invalidado")
        self.assertEqual(fp_kw.field_status, "Aprobado")

    def test_reconcile_mark_as_loaded_full_and_partial(self):
        t0 = datetime.utcnow() - timedelta(hours=3)
        t1 = datetime.utcnow() - timedelta(hours=2)
        t2 = datetime.utcnow() - timedelta(hours=1)
        _, prop = self._create_proposal(
            "uuid-rec-load", ProposalStatus.EXPORTADA, title="Carga verificada", last_modified_dspace=t0
        )
        fp_abs = FieldProposal(
            id_proposal=prop.id,
            field_name="dc.description.abstract",
            original_dspace_value=None,
            proposed_value="Abstract aprobado",
            final_value="Abstract aprobado",
            field_status="Aprobado",
        )
        fp_kw = FieldProposal(
            id_proposal=prop.id,
            field_name="dc.subject",
            original_dspace_value=None,
            proposed_value="Keywords aprobadas",
            final_value="Keywords aprobadas",
            field_status="Editado",
        )
        self.db.add_all([fp_abs, fp_kw])
        self.db.commit()

        # Carga parcial: solo abstract aparece en DSpace -> vuelve a Aprobada para reexportar keywords
        res1 = self.orchestrator.mark_as_loaded(
            self.db, prop.id, dspace_live_last_modified=t1,
            dspace_live_fields={"dc.description.abstract": "Abstract aprobado", "dc.subject": None},
        )
        self.db.refresh(prop)
        self.db.refresh(fp_abs)
        self.db.refresh(fp_kw)
        self.assertEqual(res1["reconciliation"]["status"], "PARTIAL_LOAD_REOPENED")
        self.assertEqual(prop.status.name, ProposalStatus.APROBADA)
        self.assertEqual(fp_abs.field_status, "Cargado")
        self.assertEqual(fp_kw.field_status, "Editado")

        # Re-exportar y confirmar carga completa
        self.orchestrator.export_csv_zero_empty_cells(self.db)
        res2 = self.orchestrator.mark_as_loaded(
            self.db, prop.id, dspace_live_last_modified=t2,
            dspace_live_fields={"dc.description.abstract": "Abstract aprobado", "dc.subject": "Keywords aprobadas"},
        )
        self.db.refresh(prop)
        self.db.refresh(fp_kw)
        self.assertEqual(res2["reconciliation"]["status"], "CLOSED_VERIFIED")
        self.assertEqual(prop.status.name, ProposalStatus.CERRADA)
        self.assertEqual(fp_kw.field_status, "Cargado")

    def test_csv_multivalue_delimiter_and_proposal_funding(self):
        ProposalFunding = _ms4_models.ProposalFunding
        _, prop = self._create_proposal("uuid-csv-mv", ProposalStatus.APROBADA, title="Multivalue & Funding")
        self.db.add(FieldProposal(
            id_proposal=prop.id,
            field_name="dc.subject",
            proposed_value="IA, CRIS, DSpace",
            final_value="IA, CRIS, DSpace",
            field_status="Aprobado",
        ))
        self.db.add(ProposalFunding(
            id_proposal=prop.id,
            funding_agency="ANID",
            source="Crossref",
            is_approved=True,
        ))
        self.db.add(ProposalFunding(
            id_proposal=prop.id,
            funding_agency="USACH",
            source="Crossref",
            is_approved=True,
        ))
        self.db.commit()

        batches = self.orchestrator.export_csv_zero_empty_cells(self.db)
        self.assertEqual(len(batches), 1)
        self.assertTrue(batches[0]["batch_filename"].endswith(".csv"))
        reader = list(csv.DictReader(io.StringIO(batches[0]["csv_content"])))
        self.assertEqual(reader[0]["dc.subject"], "IA || CRIS || DSpace")
        self.assertEqual(reader[0]["dc.description.sponsorship"], "ANID || USACH")

    def test_pre_import_check_batch_and_endpoint(self):
        t0 = datetime.utcnow() - timedelta(hours=2)
        t1 = datetime.utcnow() - timedelta(minutes=30)
        _, prop = self._create_proposal("uuid-preimport", ProposalStatus.APROBADA, title="Preimport", last_modified_dspace=t0)
        self.db.add(FieldProposal(
            id_proposal=prop.id,
            field_name="dc.description.abstract",
            original_dspace_value=None,
            proposed_value="Abstract IA",
            final_value="Abstract IA",
            field_status="Aprobado",
        ))
        self.db.add(FieldProposal(
            id_proposal=prop.id,
            field_name="dc.subject",
            original_dspace_value=None,
            proposed_value="IA, OpenAccess",
            final_value="IA, OpenAccess",
            field_status="Aprobado",
        ))
        self.db.commit()

        batches = self.orchestrator.export_csv_zero_empty_cells(self.db)
        batch_filename = batches[0]["batch_filename"]

        # Simular que abstract fue completado externamente antes de subir el CSV
        check_res = self.orchestrator.pre_import_check_batch(
            self.db,
            batch_filename=batch_filename,
            dspace_live_checker=lambda uid: (t1, {
                "dc.description.abstract": "Abstract manual en DSpace",
                "dc.subject": None,
            }),
        )
        self.assertTrue(check_res["regenerated"])
        self.assertEqual(check_res["results"][0]["invalidated_fields"], ["dc.description.abstract"])
        self.assertEqual(len(check_res["clean_batches"]), 1)
        self.assertEqual(check_res["clean_batches"][0]["columns"], ["dc.subject", "id"])
        self.assertIn("IA || OpenAccess", check_res["clean_batches"][0]["csv_content"])

        # Verificar endpoint FastAPI POST /batches/{batch_filename}/pre-import-check
        from fastapi.testclient import TestClient
        ms4_main = import_service_module("ms4_orchestrator", "main")
        get_db = import_service_module("ms4_orchestrator", "common.database").get_db
        ms4_main.app.dependency_overrides[get_db] = lambda: self.db
        create_signed_jwt = import_service_module("ms4_orchestrator", "common.rbac").create_signed_jwt
        client = TestClient(ms4_main.app, headers={"Authorization": f"Bearer {create_signed_jwt('Admin')}"})
        ds = import_service_module("ms4_orchestrator", "services.dspace_service")
        with patch.object(ds.DSpaceService, "get_fresh_author_metadata", new_callable=AsyncMock,
                          return_value={"dc.description.abstract": [{"value": "Abstract manual en DSpace"}]}):
            resp = client.post(f"/batches/{batch_filename}/pre-import-check")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["batch_filename"], batch_filename)
        ms4_main.app.dependency_overrides.clear()

    def test_outbox_transactional_audit_and_per_source_jobs(self):
        import asyncio
        from unittest.mock import AsyncMock, patch
        OutboxEvent = _ms4_models.OutboxEvent

        _, prop = self._create_proposal("uuid-outbox-1", ProposalStatus.EN_REVISION, title="Outbox Test")
        self.db.add(FieldProposal(
            id_proposal=prop.id,
            field_name="dc.description.abstract",
            proposed_value="Abstract outbox",
            final_value="Abstract outbox",
        ))
        self.db.commit()

        # Simular MS3 caído: la curaduría persiste Aprobada + OutboxEvent Pendiente sin bloquearse
        with patch.object(self.orchestrator.ms3, "record_audit", new_callable=AsyncMock, side_effect=RuntimeError("MS3 timeout")):
            res = asyncio.run(self.orchestrator.apply_curation(
                self.db, prop, user_id=uuid.uuid4(), decision="Aprobar"
            ))
        self.assertEqual(res["result"], "APROBADA")
        ev = self.db.query(OutboxEvent).first()
        self.assertIsNotNone(ev)
        self.assertEqual(ev.status, "Pendiente")
        self.assertEqual(ev.retry_count, 1)

        # Cuando MS3 vuelve, process_outbox_events marca Enviado enviando event_id
        with patch.object(self.orchestrator.ms3, "record_audit", new_callable=AsyncMock, return_value={"status": "recorded"}) as mock_aud:
            flush_res = asyncio.run(self.orchestrator.process_outbox_events(self.db))
        self.db.refresh(ev)
        self.assertEqual(flush_res["sent"], 2)
        self.assertEqual(ev.status, "Enviado")
        sent_ids = {c.kwargs["event_id"] for c in mock_aud.call_args_list}
        self.assertIn(str(ev.event_id), sent_ids)

        # Verificar creación de Job por fuente y job_id en dispatch_retrieval_async
        _, prop2 = self._create_proposal("uuid-jobs-src", ProposalStatus.DETECTADA, title="Jobs por fuente")
        self.db.commit()
        _orch_mod = import_service_module("ms4_orchestrator", "services.orchestrator_service")
        with patch.object(_orch_mod, "publish_event", return_value=True) as mock_pub:
            ok = self.orchestrator.dispatch_retrieval_async(self.db, prop2)
        self.assertTrue(ok)
        jobs = self.db.query(Job).filter(Job.id_proposal == prop2.id).all()
        self.assertEqual(len(jobs), 5)
        self.assertEqual({j.source for j in jobs}, set(self.orchestrator.ACTIVE_RETRIEVAL_SOURCES))
        pub_payload = mock_pub.call_args.args[1]
        self.assertIn("job_id", pub_payload)
        self.assertEqual(len(pub_payload["source_jobs"]), 5)

    def test_rf21_edit_controlled_categories_save_and_approve(self):
        adapter = import_service_module("ms4_orchestrator", "services.proposal_adapter")
        _, prop = self._create_proposal("rf21-edit", ProposalStatus.EN_REVISION, title="Curación")
        adapter.upsert_item_categories(self.db, prop.id, "OCDE", [{"code": "1.01.01", "name": "Mathematics"}])
        adapter.upsert_item_categories(self.db, prop.id, "ODS", [{"code": "9", "name": "Industria"}])
        self.db.add(_ms4_models.ProposalFunding(id_proposal=prop.id, funding_agency="Original", source="Crossref"))
        self.db.commit()
        catalog = [{"code": "1.02.01", "name": "Computer sciences", "scheme": "OCDE"},
                   {"code": "1.02.02", "name": "Information science", "scheme": "OCDE"}]
        actor = uuid.uuid4()
        with patch.object(self.orchestrator.ms2, "get_categories", new_callable=AsyncMock, return_value=catalog), \
                patch.object(self.orchestrator.ms3, "record_audit", new_callable=AsyncMock, return_value={}):
            result = asyncio.run(self.orchestrator.apply_curation(self.db, prop, actor, "Guardar",
                edited_fields={"area_ocde": ["1.02.02", "1.02.01"], "area_ods": [],
                               "dc.description.sponsorship": "ANID"}, dspace_live_fields={}))
            self.assertEqual(result["result"], "EDITADA")
            self.db.refresh(prop)
            self.assertEqual(prop.status.name, ProposalStatus.EN_REVISION)
            current = adapter.get_proposal_category_codes(self.db, prop)
            self.assertEqual(current, {"OCDE": ["1.02.02", "1.02.01"], "ODS": []})
            self.assertTrue(all(c.origin == "Curador" and c.confidence_score is None and not c.is_approved for c in prop.categories))
            fields = {f.field_name: f for f in prop.field_proposals}
            self.assertIn("Mathematics", fields["area_ocde"].proposed_value)
            self.assertEqual(fields["area_ods"].final_value, "")
            self.assertEqual(fields["dc.description.sponsorship"].final_value, "ANID")
            self.assertEqual([f.funding_agency for f in prop.fundings], ["ANID"])
            edits = [e.payload for e in self.db.query(_ms4_models.OutboxEvent).all() if e.payload.get("action") == "Editar"]
            self.assertTrue(any(e.get("field_proposal_id") and e["new_value"].get("field") == "area_ocde" and e["user_id"] == str(actor) for e in edits))
            self.assertEqual(asyncio.run(self.orchestrator.apply_curation(self.db, prop, actor, "Aprobar", dspace_live_fields={}))['result'], "APROBADA")
        row = self.orchestrator.csv_row(prop)
        self.assertEqual(row[adapter.OCDE_DSPACE_FIELD], "1.02.02 Information science || 1.02.01 Computer sciences")
        self.assertNotIn(adapter.ODS_DSPACE_FIELD, row)
        self.assertEqual(row["dc.description.sponsorship"], "ANID")

    def test_rf21_rejects_invalid_duplicate_or_live_existing_classifications(self):
        from fastapi import HTTPException
        adapter = import_service_module("ms4_orchestrator", "services.proposal_adapter")
        _, prop = self._create_proposal("rf21-invalid", ProposalStatus.EN_REVISION)
        adapter.upsert_item_categories(self.db, prop.id, "OCDE", [{"code": "1.01.01", "name": "Mathematics"}])
        self.db.commit()
        for codes in (["inventado"], ["1.01.01", "1.01.01"], ["1.01.01", "2", "3"]):
            with patch.object(self.orchestrator.ms2, "get_categories", new_callable=AsyncMock, return_value=[{"code": "1.01.01", "name": "Mathematics"}]), self.assertRaises(HTTPException) as err:
                asyncio.run(self.orchestrator.apply_curation(self.db, prop, uuid.uuid4(), "Guardar", {"area_ocde": codes}, dspace_live_fields={}))
            self.assertEqual(err.exception.status_code, 422)
            self.db.rollback()
        with self.assertRaises(adapter.InvalidStateTransitionError):
            asyncio.run(self.orchestrator.apply_curation(self.db, prop, uuid.uuid4(), "Guardar", {"area_ocde": []}, dspace_live_fields={"area_ocde": "Existe"}))
        self.db.rollback()
        self.assertEqual(adapter.get_proposal_category_codes(self.db, prop)["OCDE"], ["1.01.01"])

    def test_3nf_categories_funding_audit_per_field_and_reprocess_exclusions(self):
        import asyncio
        from unittest.mock import AsyncMock, patch
        OutboxEvent = _ms4_models.OutboxEvent
        ProposalFunding = _ms4_models.ProposalFunding
        ItemCategory = _ms4_models.ItemCategory
        upsert_item_categories = import_service_module("ms4_orchestrator", "services.proposal_adapter").upsert_item_categories
        proposal_to_queue_dict = import_service_module("ms4_orchestrator", "services.proposal_adapter").proposal_to_queue_dict

        # 1. _apply_consolidated_metadata no escribe dc.description.sponsorship en FieldProposal
        _, prop = self._create_proposal("uuid-3nf-test", ProposalStatus.EN_REVISION, title="3NF Paper")
        self.orchestrator._apply_consolidated_metadata(self.db, prop, {
            "abstract": "Resumen 3NF",
            "author_keywords": ["IA", "DSpace"],
            "funding_agency": "ANID",
            "funders": [{"agency": "ANID"}, {"agency": "CORFO"}],
        })
        fp_names = {fp.field_name for fp in prop.field_proposals}
        self.assertNotIn("dc.description.sponsorship", fp_names)
        self.assertNotIn("area_ocde", fp_names)
        self.assertNotIn("area_ods", fp_names)
        self.assertEqual(len(prop.fundings), 2)

        upsert_item_categories(self.db, prop.id, "OCDE", ["1.2 Ciencias de la Computación"], origin="LLM")
        upsert_item_categories(self.db, prop.id, "ODS", ["9 Industria, Innovación e Infraestructura"], origin="LLM")
        self.db.commit()
        self.db.refresh(prop)

        q_dict = proposal_to_queue_dict(prop)
        self.assertEqual(q_dict["area_ocde"], ["1.2 Ciencias de la Computación"])
        self.assertEqual(q_dict["area_ods"], ["9 Industria, Innovación e Infraestructura"])
        self.assertEqual(q_dict["fuente_financiamiento"], ["ANID", "CORFO"])

        # 2. apply_curation aprueba ProposalFunding/ItemCategory y emite AuditLog por cada FieldProposal
        with patch.object(self.orchestrator.ms3, "record_audit", new_callable=AsyncMock, return_value={"status": "recorded"}):
            res = asyncio.run(self.orchestrator.apply_curation(
                self.db, prop, user_id=uuid.uuid4(), decision="Editar",
                edited_fields={"dc.description.abstract": "Resumen Editado"},
            ))
        self.assertEqual(res["result"], "APROBADA")
        self.assertTrue(all(f.is_approved for f in self.db.query(ProposalFunding).filter(ProposalFunding.id_proposal == prop.id).all()))
        self.assertTrue(all(c.is_approved for c in self.db.query(ItemCategory).filter(ItemCategory.id_proposal == prop.id).all()))

        outbox_rows = self.db.query(OutboxEvent).filter(OutboxEvent.status == "Enviado").all()
        per_field_rows = [ev for ev in outbox_rows if ev.payload.get("field_proposal_id") is not None]
        proposal_level_rows = [ev for ev in outbox_rows if ev.payload.get("field_proposal_id") is None]
        self.assertEqual(len(per_field_rows), len(prop.field_proposals))
        self.assertEqual(len(proposal_level_rows), 1)
        self.assertEqual(proposal_level_rows[0].payload["action"], "Editar")
        actions_by_field = {ev.payload["new_value"]["field"]: ev.payload["action"] for ev in per_field_rows}
        self.assertEqual(actions_by_field["dc.description.abstract"], "Editar")
        self.assertEqual(actions_by_field["dc.subject"], "Aprobar")

        # 3. Export CSV incluye ProposalFunding e ItemCategory aprobados con ' || '
        batches = self.orchestrator.export_csv_zero_empty_cells(self.db)
        self.assertEqual(len(batches), 1)
        row = list(csv.DictReader(io.StringIO(batches[0]["csv_content"])))[0]
        self.assertEqual(row["dc.description.sponsorship"], "ANID || CORFO")
        self.assertEqual(row["area_ocde"], "1.2 Ciencias de la Computación")
        self.assertEqual(row["area_ods"], "9 Industria, Innovación e Infraestructura")

        # 4. Exclusión histórica al reprocesar ítem rechazado (force_reprocess=True)
        _, prop_rej = self._create_proposal("uuid-reprocess-excl", ProposalStatus.EN_REVISION, title="Paper Reproceso")
        self.db.add(FieldProposal(
            id_proposal=prop_rej.id,
            field_name="metadatos_recuperados",
            proposed_value='{"doi": "10.1234/rechazado", "title": "Titulo Malo", "sources": ["Crossref"]}',
        ))
        self.db.add(FieldProposal(
            id_proposal=prop_rej.id,
            field_name="dc.description.abstract",
            proposed_value="Abstract malo",
            source="OpenAlex",
        ))
        self.db.commit()
        with patch.object(self.orchestrator.ms3, "record_audit", new_callable=AsyncMock, return_value={"status": "recorded"}):
            asyncio.run(self.orchestrator.apply_curation(
                self.db, prop_rej, user_id=uuid.uuid4(), decision="Rechazar", rejection_reason="Match incorrecto"
            ))

        new_prop, msg = self.orchestrator.handle_detection(
            self.db, uuid_dspace="uuid-reprocess-excl", title="Paper Reproceso", force_reprocess=True
        )
        self.assertEqual(msg, "CREADA_Y_EN_RECUPERACION")
        _orch_mod = import_service_module("ms4_orchestrator", "services.orchestrator_service")
        with patch.object(_orch_mod, "publish_event", return_value=True) as mock_pub2:
            self.orchestrator.dispatch_retrieval_async(self.db, new_prop)
        excl_payload = mock_pub2.call_args.args[1]
        self.assertEqual(excl_payload["excluded_dois"], ["10.1234/rechazado"])
        self.assertEqual(excl_payload["excluded_titles"], ["Titulo Malo"])
        self.assertIn("Crossref", excl_payload["excluded_sources"])
        self.assertIn("OpenAlex", excl_payload["excluded_sources"])

        # 5. Endpoint POST /dspace/enrichment-queue/{item_id}/reject con UUID y metadatos_recuperados previo
        from fastapi.testclient import TestClient
        _, prop_ep = self._create_proposal(str(uuid.uuid4()), ProposalStatus.COINCIDENCIA_DUDOSA, title="Reject Endpoint Test")
        self.db.add(FieldProposal(
            id_proposal=prop_ep.id,
            field_name="metadatos_recuperados",
            proposed_value='{"doi": "10.9999/bad", "best_source": "Crossref"}',
            source="Crossref",
        ))
        self.db.commit()
        ms4_main = import_service_module("ms4_orchestrator", "main")
        get_db = import_service_module("ms4_orchestrator", "common.database").get_db
        ms4_main.app.dependency_overrides[get_db] = lambda: self.db
        create_signed_jwt = import_service_module("ms4_orchestrator", "common.rbac").create_signed_jwt
        client = TestClient(ms4_main.app, headers={"Authorization": f"Bearer {create_signed_jwt('Admin')}"})
        resp = client.post(
            f"/dspace/enrichment-queue/{prop_ep.id}/reject",
            json={"reason": "Coincidencia incorrecta", "user_id": str(uuid.uuid4())},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["status"], "REJECTED")
        ms4_main.app.dependency_overrides.clear()


if __name__ == "__main__":
    unittest.main()
