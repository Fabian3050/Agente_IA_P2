import os
import sys
import unittest
import uuid
from datetime import datetime, timedelta
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock, patch
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from tests.test_utils import create_sqlite_test_engine, import_service_module

_ms4_models = import_service_module("ms4_orchestrator", "models")
Base = import_service_module("ms4_orchestrator", "common.database").Base
Status = _ms4_models.Status
ProposalStatus = _ms4_models.ProposalStatus
DSpaceItem = _ms4_models.DSpaceItem
EnrichmentProposal = _ms4_models.EnrichmentProposal
FieldProposal = _ms4_models.FieldProposal
DSpacePublicationAuthor = _ms4_models.DSpacePublicationAuthor
ORCID_A = "0000-0002-1825-0097"
ORCID_B = "0000-0001-5109-3700"
seed_statuses = import_service_module("ms4_orchestrator", "services.seed_service").seed_statuses
create_signed_jwt = import_service_module("ms4_orchestrator", "common.rbac").create_signed_jwt


class TestRBACMatrix(unittest.TestCase):
    def setUp(self):
        self.engine = create_sqlite_test_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        Base.metadata.create_all(bind=self.engine)
        self.db = SessionLocal()
        seed_statuses(self.db)

        st_dub = self.db.query(Status).filter(Status.name == ProposalStatus.COINCIDENCIA_DUDOSA).first()
        # Publicación del Académico A
        it_a = DSpaceItem(uuid_dspace=str(uuid.uuid4()), title="Pub A", doi="10.1/a")
        self.db.add(it_a)
        self.db.flush()
        self.prop_a = EnrichmentProposal(id_dspace_item=it_a.id, id_status=st_dub.id, proposal_number=1, is_active=True)
        self.db.add(self.prop_a)
        self.db.flush()
        self.db.add(FieldProposal(
            id_proposal=self.prop_a.id,
            field_name="metadatos_recuperados",
            proposed_value='{"orcid": "0000-0002-1825-0097"}',
        ))

        # Publicación del Académico B
        it_b = DSpaceItem(uuid_dspace=str(uuid.uuid4()), title="Pub B", doi="10.1/b")
        self.db.add(it_b)
        self.db.flush()
        self.prop_b = EnrichmentProposal(id_dspace_item=it_b.id, id_status=st_dub.id, proposal_number=1, is_active=True)
        self.db.add(self.prop_b)
        self.db.flush()
        self.db.add(FieldProposal(
            id_proposal=self.prop_b.id,
            field_name="metadatos_recuperados",
            proposed_value='{"orcid": "0000-0001-5109-3700", "abstract": "Mención 0000-0002-1825-0097"}',
        ))
        self.uuid_a, self.uuid_b = it_a.uuid_dspace, it_b.uuid_dspace
        self.db.add_all([
            DSpacePublicationAuthor(id_dspace_item=it_a.id, identity_type="orcid",
                                   identity_value=ORCID_A, verified_at=datetime.utcnow()),
            DSpacePublicationAuthor(id_dspace_item=it_b.id, identity_type="orcid",
                                   identity_value=ORCID_B, verified_at=datetime.utcnow()),
        ])
        self.db.commit()

        self.ms4_main = import_service_module("ms4_orchestrator", "main")
        self.get_db_ms4 = import_service_module("ms4_orchestrator", "common.database").get_db
        self.ms4_main.app.dependency_overrides[self.get_db_ms4] = lambda: self.db
        self.client_ms4 = TestClient(self.ms4_main.app)

        self.h_admin = {"Authorization": f"Bearer {create_signed_jwt('Admin')}"}
        self.h_curator = {"Authorization": f"Bearer {create_signed_jwt('Curador_VRIIC')}"}
        self.h_acad_a = {"Authorization": f"Bearer {create_signed_jwt('Academico', orcid=ORCID_A)}"}
        self.h_acad_b = {"Authorization": f"Bearer {create_signed_jwt('Academico', orcid=ORCID_B)}"}
        self.dspace_service = MagicMock()
        self.dspace_service.get_fresh_author_metadata = AsyncMock(side_effect=lambda uid: {
            "dc.contributor.author.orcid": [
                {"value": ORCID_A if uid == self.uuid_a else ORCID_B}
            ],
        })
        self.dspace_mod = import_service_module("ms4_orchestrator", "api.dspace_router")
        self.ms4_main.app.dependency_overrides[self.dspace_mod.get_dspace_service] = lambda: self.dspace_service

    def tearDown(self):
        self.ms4_main.app.dependency_overrides.clear()
        self.db.close()

    @contextmanager
    def ms3_client(self):
        """Crea usuarios reales de prueba correspondientes a los JWT de la matriz."""
        ms3_main = import_service_module("ms3_auth", "main")
        ms3_models = import_service_module("ms3_auth", "models")
        get_db = import_service_module("ms3_auth", "common.database").get_db
        seed_roles = import_service_module("ms3_auth", "services.seed_service").seed_roles
        verify_token = import_service_module("ms3_auth", "common.rbac").verify_jwt_token
        engine = create_sqlite_test_engine(
            "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool,
        )
        ms3_models.Role.metadata.create_all(bind=engine)
        db = sessionmaker(autocommit=False, autoflush=False, bind=engine)()
        try:
            seed_roles(db)
            for headers, role_name in (
                (self.h_admin, "Admin"), (self.h_curator, "Curador_VRIIC"),
                (self.h_acad_a, "Academico"),
            ):
                claims = verify_token(headers["Authorization"].split(" ", 1)[1])
                role = db.query(ms3_models.Role).filter(ms3_models.Role.name == role_name).first()
                db.add(ms3_models.User(
                    id=uuid.UUID(claims["sub"]), id_role=role.id,
                    name="Usuario", last_name="Prueba",
                    email=f"{role_name.lower()}@usach.cl", is_active=True,
                    approval_status="APPROVED", orcid=claims.get("orcid"),
                ))
                db.flush()
                db.add(ms3_models.AuthSession(jti=uuid.UUID(claims["jti"]), user_id=uuid.UUID(claims["sub"]), expires_at=datetime.utcfromtimestamp(claims["exp"])))
            db.commit()
            ms3_main.app.dependency_overrides[get_db] = lambda: db
            yield TestClient(ms3_main.app)
        finally:
            ms3_main.app.dependency_overrides.pop(get_db, None)
            db.close()
            engine.dispose()

    def test_seg04_registered_routes_match_reference_policy(self):
        """Inspecciona las rutas efectivas de las cuatro aplicaciones reales."""
        from common.route_authorization import validate_route_authorization
        for key, module in (("ms1", "ms1_retrieval"), ("ms2", "ms2_classification"),
                            ("ms3", "ms3_auth"), ("ms4", "ms4_orchestrator")):
            with self.subTest(service=key):
                main = import_service_module(module, "main")
                validate_route_authorization(main.app, key)

    def test_seg04_all_protected_routes_reject_unauthorized_requests(self):
        """Las rutas reales deben rechazar antes de ejecutar lógica de negocio."""
        import re
        from common.route_authorization import ROUTE_POLICIES, validate_route_authorization

        def check(client, key):
            for (method, path), roles in ROUTE_POLICIES[key].items():
                if not isinstance(roles, frozenset):
                    continue
                url = re.sub(r"\{[^}]+\}", str(uuid.uuid4()), path)
                request_args = {"json": {}} if method in ("POST", "PATCH", "PUT") else {}
                with self.subTest(service=key, method=method, path=path, role="anonymous"):
                    self.assertEqual(client.request(method, url, **request_args).status_code, 401)
                for role, headers in (
                    ("Curador_VRIIC", self.h_curator), ("Academico", self.h_acad_a),
                ):
                    if role not in roles:
                        with self.subTest(service=key, method=method, path=path, role=role):
                            self.assertEqual(client.request(
                                method, url, headers=headers, **request_args
                            ).status_code, 403)

        validate_route_authorization(self.ms4_main.app, "ms4")
        check(self.client_ms4, "ms4")
        ms1_main = import_service_module("ms1_retrieval", "main")
        validate_route_authorization(ms1_main.app, "ms1")
        get_db = import_service_module("ms1_retrieval", "common.database").get_db
        # Las solicitudes denegadas no deben consultar la base de datos.
        ms1_main.app.dependency_overrides[get_db] = lambda: self.db
        try:
            check(TestClient(ms1_main.app), "ms1")
        finally:
            ms1_main.app.dependency_overrides.pop(get_db, None)
        with self.ms3_client() as client:
            check(client, "ms3")

    def test_rf37_operational_notifications_scoped_and_without_audit(self):
        self.db.add_all([
            _ms4_models.Job(id_proposal=self.prop_a.id, stage="Recuperacion", source="Crossref", status="Fallido", last_error="private diagnostic A"),
            _ms4_models.Job(id_proposal=self.prop_b.id, stage="Clasificacion", status="Reintentando", last_error="private diagnostic B"),
            _ms4_models.ProposalStatusHistory(id_proposal=self.prop_a.id, to_status_id=self.prop_a.id_status, trigger_event="Match_dudoso"),
            _ms4_models.CampaignRun(status="COMPLETED", config={}, progress={"failed_count": 1, "last_error": "private campaign diagnostic"}),
        ])
        self.db.commit()
        endpoint = "/dspace/notifications"
        self.assertEqual(self.client_ms4.get(endpoint).status_code, 401)
        for h in (self.h_admin, self.h_curator):
            r = self.client_ms4.get(endpoint, headers=h)
            self.assertEqual(r.status_code, 200)
            self.assertIn("Pub A", r.text)
            self.assertIn("Pub B", r.text)
            self.assertIn("Campaña finalizada", r.text)
            self.assertNotIn("private", r.text)
            self.assertTrue(any(n["level"] == "error" for n in r.json()))
        r = self.client_ms4.get(endpoint, headers=self.h_acad_a)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Pub A", r.text)
        self.assertNotIn("Pub B", r.text)
        self.assertNotIn("Campaña", r.text)
        self.assertNotIn("private", r.text)
        self.assertEqual(self.client_ms4.get(endpoint + "?limit=1", headers=self.h_admin).json().__len__(), 1)
        self.assertEqual(self.client_ms4.get("/dspace/curation-catalog", headers=self.h_acad_a).status_code, 403)

    def test_seg05_all_academic_reads_use_same_author_index(self):
        for headers, expected in ((self.h_acad_a, self.prop_a.id), (self.h_acad_b, self.prop_b.id)):
            with self.subTest(proposal=expected):
                r = self.client_ms4.get("/dspace/enrichment-queue?size=1", headers=headers)
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.json()["total"], 1)
                self.assertEqual(r.json()["items"][0]["id"], str(expected))
                stats = self.client_ms4.get("/dspace/enrichment-queue/stats", headers=headers)
                self.assertEqual(stats.json()["total_en_cola"], 1)
                dashboard = self.client_ms4.get("/dspace/dashboard-stats", headers=headers)
                self.assertEqual(dashboard.json()["total_publicaciones_propias"], 1)
                pending = self.client_ms4.get(f"/dspace/validation-records?orcid={ORCID_B}", headers=headers)
                self.assertEqual([row["id"] for row in pending.json()], [str(expected)])
        for invalid in (None, "%", "0000-0002-1825-0098", ORCID_A + "extra"):
            headers = {"Authorization": f"Bearer {create_signed_jwt('Academico', orcid=invalid)}"}
            self.assertEqual(self.client_ms4.get("/dspace/enrichment-queue", headers=headers).json()["total"], 0)
            self.assertEqual(self.client_ms4.get("/dspace/dashboard-stats", headers=headers).json()["total_publicaciones_propias"], 0)
            self.assertEqual(self.client_ms4.get("/dspace/validation-records", headers=headers).json(), [])
            self.assertEqual(self.client_ms4.post(f"/dspace/validation-records/{self.prop_a.id}/validate", headers=headers).status_code, 403)
        for headers in (self.h_admin, self.h_curator):
            self.assertEqual(self.client_ms4.get("/dspace/enrichment-queue", headers=headers).json()["total"], 2)

    def test_seg05_validation_ownership_live_and_session_actor(self):
        from common.rbac import verify_jwt_token
        for identifier in (self.prop_b.id, self.uuid_b, uuid.uuid4()):
            response = self.client_ms4.post(f"/dspace/validation-records/{identifier}/validate", headers=self.h_acad_a)
            self.assertEqual(response.status_code, 403)
        self.dspace_service.get_fresh_author_metadata.assert_not_awaited()

        # La autoría eliminada de DSpace tras indexación impide validar.
        self.dspace_service.get_fresh_author_metadata.side_effect = None
        self.dspace_service.get_fresh_author_metadata.return_value = {"dc.contributor.author.orcid": [{"value": ORCID_B}]}
        response = self.client_ms4.post(f"/dspace/validation-records/{self.prop_a.id}/validate", headers=self.h_acad_a)
        self.assertEqual(response.status_code, 403)
        self.db.refresh(self.prop_a)
        self.assertEqual(self.prop_a.status.name, ProposalStatus.COINCIDENCIA_DUDOSA)
        self.dspace_service.get_fresh_author_metadata.side_effect = RuntimeError("DSpace no disponible")
        self.assertEqual(self.client_ms4.post(f"/dspace/validation-records/{self.prop_a.id}/validate", headers=self.h_acad_a).status_code, 503)
        self.dspace_service.get_fresh_author_metadata.side_effect = None
        self.dspace_service.get_fresh_author_metadata.return_value = {"dc.contributor.author.orcid": [{"value": ORCID_A}]}
        r = self.client_ms4.post(
            f"/dspace/validation-records/{self.uuid_a}/validate?user_id={uuid.uuid4()}",
            headers=self.h_acad_a,
        )
        self.assertEqual(r.status_code, 200)
        OutboxEvent = _ms4_models.OutboxEvent
        audit = self.db.query(OutboxEvent).filter(OutboxEvent.status == "Pendiente").one()
        self.assertEqual(audit.payload["user_id"], verify_jwt_token(
            self.h_acad_a["Authorization"].split()[1])["sub"])
        self.assertEqual(audit.payload["action"], "Validar")
        self.assertEqual(audit.payload["proposal_id"], str(self.prop_a.id))
        self.assertEqual(self.client_ms4.post(
            f"/dspace/validation-records/{self.prop_a.id}/validate", headers=self.h_acad_a
        ).status_code, 409)

    def test_seg05_expired_index_and_person_relationship(self):
        self.db.query(DSpacePublicationAuthor).filter(
            DSpacePublicationAuthor.id_dspace_item == self.prop_a.id_dspace_item
        ).update({"verified_at": datetime.utcnow()-timedelta(hours=25)})
        self.db.commit()
        self.assertEqual(self.client_ms4.get("/dspace/enrichment-queue", headers=self.h_acad_a).json()["total"], 0)
        self.assertEqual(self.client_ms4.post(f"/dspace/validation-records/{self.prop_a.id}/validate", headers=self.h_acad_a).status_code, 403)

        from services.publication_access import replace_author_index
        person = str(uuid.uuid4())
        replace_author_index(self.db, {self.uuid_a: {("person", person)},
                                      self.uuid_b: {("orcid", ORCID_B)}}, datetime.utcnow(),
                             {person: ORCID_A})
        self.db.commit()
        self.assertEqual(self.client_ms4.get("/dspace/enrichment-queue", headers=self.h_acad_a).json()["total"], 1)
        self.dspace_service.get_fresh_author_metadata.side_effect = lambda uid: (
            {"dc.contributor.author": [{"value": "Autor", "authority": person, "confidence": 600}]}
            if uid == self.uuid_a else {"person.identifier.orcid": [{"value": ORCID_A}]}
        )
        with patch.object(import_service_module("ms4_orchestrator", "clients.ms_clients").MS3Client, "record_audit_sync"):
            self.assertEqual(self.client_ms4.post(
                f"/dspace/validation-records/{self.prop_a.id}/validate", headers=self.h_acad_a
            ).status_code, 200)
        # Una instantánea más antigua no puede restituir asociaciones eliminadas.
        replace_author_index(self.db, {}, datetime.utcnow())
        self.db.commit()
        replace_author_index(self.db, {self.uuid_a: {("orcid", ORCID_A)}},
                             datetime.utcnow()-timedelta(hours=1))
        self.db.commit()
        self.assertEqual(self.db.query(DSpacePublicationAuthor).count(), 0)

    def test_ms4_rbac_matrix_permissions(self):
        # 1. Sin token -> 401 Unauthorized
        self.assertEqual(self.client_ms4.get("/dspace/dashboard-stats").status_code, 401)

        # 2. Dashboard: Académico recibe limited_view=True
        r_dash_acad = self.client_ms4.get("/dspace/dashboard-stats", headers=self.h_acad_a)
        self.assertEqual(r_dash_acad.status_code, 200)
        self.assertTrue(r_dash_acad.json()["limited_view"])
        self.assertEqual(r_dash_acad.json()["total_publicaciones_propias"], 1)

        # 3. Consultar publicaciones y validar propias (Académico solo ve/valida las suyas)
        r_val_acad = self.client_ms4.get(f"/dspace/validation-records?orcid={ORCID_B}", headers=self.h_acad_a)
        self.assertEqual(r_val_acad.status_code, 200)
        # Aunque intentó spoofear orcid de B, el servidor fuerza su propio ORCID (A)
        self.assertEqual(len(r_val_acad.json()), 1)
        self.assertEqual(r_val_acad.json()[0]["id"], str(self.prop_a.id))

        # Académico NO puede validar publicación de B (403), pero SÍ la suya (200)
        r_val_b = self.client_ms4.post(f"/dspace/validation-records/{self.prop_b.id}/validate", headers=self.h_acad_a)
        self.assertEqual(r_val_b.status_code, 403)
        with patch.object(import_service_module("ms4_orchestrator", "clients.ms_clients").MS3Client, "record_audit_sync"):
            r_val_a = self.client_ms4.post(f"/dspace/validation-records/{self.prop_a.id}/validate", headers=self.h_acad_a)
        self.assertEqual(r_val_a.status_code, 200)

        # 4. Académico NO puede modificar, aprobar, rechazar, reprocesar, enriquecer ni exportar CSV (403)
        self.assertEqual(self.client_ms4.patch(f"/dspace/enrichment-queue/{self.prop_b.id}", json={}, headers=self.h_acad_a).status_code, 403)
        self.assertEqual(self.client_ms4.post(f"/dspace/enrichment-queue/{self.prop_b.id}/approve", headers=self.h_acad_a).status_code, 403)
        self.assertEqual(self.client_ms4.post(f"/dspace/enrichment-queue/{self.prop_b.id}/reject", json={}, headers=self.h_acad_a).status_code, 403)
        self.assertEqual(self.client_ms4.post(f"/dspace/enrichment-queue/{self.prop_b.id}/requeue", headers=self.h_acad_a).status_code, 403)
        self.assertEqual(self.client_ms4.post("/dspace/enrichment-queue/export-csv", headers=self.h_acad_a).status_code, 403)
        self.assertEqual(self.client_ms4.post("/dspace/campaign/start", headers=self.h_acad_a).status_code, 403)

        # 5. Curador NO puede lanzar ni detener campañas ni limpiar caché (403), pero SÍ puede aprobar/rechazar/CSV
        self.assertEqual(self.client_ms4.post("/dspace/campaign/start", headers=self.h_curator).status_code, 403)
        self.assertEqual(self.client_ms4.post("/dspace/campaign/stop", headers=self.h_curator).status_code, 403)
        self.assertEqual(self.client_ms4.delete("/dspace/cache", headers=self.h_curator).status_code, 403)
        self.assertEqual(self.client_ms4.get("/dspace/campaign/status", headers=self.h_curator).status_code, 200)
        self.assertEqual(self.client_ms4.post(f"/dspace/enrichment-queue/{self.prop_b.id}/reject", json={"reason": "test"}, headers=self.h_curator).status_code, 200)

    def test_ms3_and_ms1_admin_only_endpoints(self):
        with self.ms3_client() as client_ms3:
            self.assertEqual(client_ms3.get("/auth/users", headers=self.h_curator).status_code, 403)
            self.assertEqual(client_ms3.get("/auth/users", headers=self.h_acad_a).status_code, 403)
            self.assertEqual(client_ms3.get("/audit/", headers=self.h_curator).status_code, 403)
            self.assertEqual(client_ms3.get("/audit/", headers=self.h_acad_a).status_code, 403)

        ms1_main = import_service_module("ms1_retrieval", "main")
        client_ms1 = TestClient(ms1_main.app)
        self.assertEqual(client_ms1.patch("/sources/Crossref/status", json={"is_active": False}, headers=self.h_curator).status_code, 403)
        self.assertEqual(client_ms1.patch("/sources/Crossref/status", json={"is_active": False}, headers=self.h_acad_a).status_code, 403)

    def test_seg01_alternative_routes_bulk_admin_default_deny_and_legacy_removed(self):
        # 1. Endpoints heredados /items/ eliminados (404)
        self.assertEqual(self.client_ms4.get("/items/", headers=self.h_admin).status_code, 404)
        self.assertEqual(self.client_ms4.post("/items/", json={}, headers=self.h_admin).status_code, 404)

        # 2. Denegación por defecto: token sin rol o con rol desconocido -> 403
        h_no_role = {"Authorization": f"Bearer {create_signed_jwt(role=None)}"}
        h_unknown_role = {"Authorization": f"Bearer {create_signed_jwt(role='Invitado')}"}
        for hdrs in (h_no_role, h_unknown_role):
            self.assertEqual(self.client_ms4.get("/dspace/dashboard-stats", headers=hdrs).status_code, 403)
            self.assertEqual(self.client_ms4.get("/dspace/validation-records", headers=hdrs).status_code, 403)
            self.assertEqual(self.client_ms4.post("/detect", json={"uuid_dspace": "u-x"}, headers=hdrs).status_code, 403)

        # 3. Rutas alternativas de MS4 (/detect, /pipeline/{id}, /curate/{id}) bloqueadas para sin auth (401) y Académico (403)
        self.assertEqual(self.client_ms4.post("/detect", json={"uuid_dspace": "u-x"}).status_code, 401)
        self.assertEqual(self.client_ms4.post("/detect", json={"uuid_dspace": "u-x"}, headers=self.h_acad_a).status_code, 403)
        self.assertEqual(self.client_ms4.post(f"/pipeline/{self.prop_a.id}", headers=self.h_acad_a).status_code, 403)
        self.assertEqual(self.client_ms4.post(f"/curate/{self.prop_a.id}", json={"user_id": str(uuid.uuid4()), "decision": "Aprobar"}, headers=self.h_acad_a).status_code, 403)

        # Curador SÍ puede ejecutar /detect y /curate/{id}
        r_det = self.client_ms4.post("/detect", json={"uuid_dspace": "uuid-cur-det", "title": "Det Cur"}, headers=self.h_curator)
        self.assertEqual(r_det.status_code, 200)

        # 4. Operaciones masivas y confirmación de carga restringidas a Admin (Curador -> 403)
        self.assertEqual(self.client_ms4.post("/v3/proposals/detect-missing", json={"items": []}, headers=self.h_curator).status_code, 403)
        self.assertEqual(self.client_ms4.post("/dspace/enrich-next", headers=self.h_curator).status_code, 403)
        self.assertEqual(self.client_ms4.post(f"/v3/proposals/{self.prop_a.id}/mark-loaded", headers=self.h_curator).status_code, 403)
        self.assertEqual(self.client_ms4.post(f"/v3/proposals/{self.prop_a.id}/mark-closed", headers=self.h_curator).status_code, 403)

        # Admin SÍ puede ejecutar /v3/proposals/detect-missing
        self.assertEqual(self.client_ms4.post("/v3/proposals/detect-missing", json={"items": []}, headers=self.h_admin).status_code, 200)

    def test_seg01_pending_fixes_and_extended_matrix(self):
        # 1. Curador ejecuta detección masiva con persistencia -> 403
        r_cur_persist = self.client_ms4.get("/dspace/count-missing?save_to_db=true", headers=self.h_curator)
        self.assertEqual(r_cur_persist.status_code, 403)

        # 2 y 3. count-missing con mock de DSpaceService: Curador sin persistencia -> 200, Admin con persistencia -> 200
        dspace_router_mod = import_service_module("ms4_orchestrator", "api.dspace_router")
        mock_dspace_svc = MagicMock()
        mock_dspace_svc.count_missing_metadata_optimized = AsyncMock(
            return_value={"total_items": 10, "total_sin_abstract": 2, "total_sin_doi": 1}
        )
        ms4_main = import_service_module("ms4_orchestrator", "main")
        ms4_main.app.dependency_overrides[dspace_router_mod.get_dspace_service] = lambda: mock_dspace_svc
        try:
            r_cur_read = self.client_ms4.get("/dspace/count-missing?save_to_db=false", headers=self.h_curator)
            self.assertEqual(r_cur_read.status_code, 200)

            r_adm_persist = self.client_ms4.get("/dspace/count-missing?save_to_db=true", headers=self.h_admin)
            self.assertEqual(r_adm_persist.status_code, 200)
        finally:
            ms4_main.app.dependency_overrides[dspace_router_mod.get_dspace_service] = lambda: self.dspace_service

        # 4. Curador ejecuta verificación previa a la carga -> 403
        r_cur_precheck = self.client_ms4.post("/batches/test_batch.csv/pre-import-check", headers=self.h_curator)
        self.assertEqual(r_cur_precheck.status_code, 403)

        # 5 y 6. Curador y Académico consultan auditoría de una publicación -> 403
        with self.ms3_client() as client_ms3:
            self.assertEqual(client_ms3.get(f"/audit/{self.prop_a.id}", headers=self.h_curator).status_code, 403)
            self.assertEqual(client_ms3.get(f"/audit/{self.prop_a.id}", headers=self.h_acad_a).status_code, 403)

        # 7 y 8. Usuario sin token ejecuta /pipeline/{id} y /curate/{id} -> 401
        self.assertEqual(self.client_ms4.post(f"/pipeline/{self.prop_a.id}").status_code, 401)
        self.assertEqual(
            self.client_ms4.post(
                f"/curate/{self.prop_a.id}",
                json={"user_id": str(uuid.uuid4()), "decision": "Aprobar"},
            ).status_code,
            401,
        )

        # 9. Curador ejecuta curaduría autorizada (/curate/{id}) -> 200
        st_rev = self.db.query(Status).filter(Status.name == ProposalStatus.EN_REVISION).first()
        it_rev = DSpaceItem(uuid_dspace="uuid-cur-rev", title="Pub Rev", doi="10.1/rev")
        self.db.add(it_rev)
        self.db.flush()
        prop_rev = EnrichmentProposal(id_dspace_item=it_rev.id, id_status=st_rev.id, proposal_number=1, is_active=True)
        self.db.add(prop_rev)
        self.db.commit()
        self.db.add(FieldProposal(id_proposal=prop_rev.id, field_name="dc.subject", proposed_value="Nuevo"))
        self.db.commit()
        svc = import_service_module("ms4_orchestrator", "services.dspace_service")
        with patch.object(svc, "live_curation_snapshot", new_callable=AsyncMock, return_value={"dspace_live_fields": {}}):
            r_curate = self.client_ms4.post(
                f"/curate/{prop_rev.id}",
                json={"user_id": str(uuid.uuid4()), "decision": "Aprobar"},
                headers=self.h_curator,
            )
        self.assertEqual(r_curate.status_code, 200)

        # 10. Administrador consulta auditoría (/audit/ y /audit/{id}) -> 200
        with self.ms3_client() as client_ms3:
            self.assertEqual(client_ms3.get("/audit/", headers=self.h_admin).status_code, 200)
            self.assertEqual(client_ms3.get(f"/audit/{self.prop_a.id}", headers=self.h_admin).status_code, 200)


if __name__ == "__main__":
    unittest.main()
