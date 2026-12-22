import os
import sys
import unittest
import uuid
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
        it_a = DSpaceItem(uuid_dspace="uuid-acad-a", title="Pub A", doi="10.1/a")
        self.db.add(it_a)
        self.db.flush()
        self.prop_a = EnrichmentProposal(id_dspace_item=it_a.id, id_status=st_dub.id, proposal_number=1, is_active=True)
        self.db.add(self.prop_a)
        self.db.flush()
        self.db.add(FieldProposal(
            id_proposal=self.prop_a.id,
            field_name="metadatos_recuperados",
            proposed_value='{"orcid": "0000-0001-1111-1111"}',
        ))

        # Publicación del Académico B
        it_b = DSpaceItem(uuid_dspace="uuid-acad-b", title="Pub B", doi="10.1/b")
        self.db.add(it_b)
        self.db.flush()
        self.prop_b = EnrichmentProposal(id_dspace_item=it_b.id, id_status=st_dub.id, proposal_number=1, is_active=True)
        self.db.add(self.prop_b)
        self.db.flush()
        self.db.add(FieldProposal(
            id_proposal=self.prop_b.id,
            field_name="metadatos_recuperados",
            proposed_value='{"orcid": "0000-0002-2222-2222"}',
        ))
        self.db.commit()

        self.ms4_main = import_service_module("ms4_orchestrator", "main")
        self.get_db_ms4 = import_service_module("ms4_orchestrator", "common.database").get_db
        self.ms4_main.app.dependency_overrides[self.get_db_ms4] = lambda: self.db
        self.client_ms4 = TestClient(self.ms4_main.app)

        self.h_admin = {"Authorization": f"Bearer {create_signed_jwt('Admin')}"}
        self.h_curator = {"Authorization": f"Bearer {create_signed_jwt('Curador_VRIIC')}"}
        self.h_acad_a = {"Authorization": f"Bearer {create_signed_jwt('Academico', orcid='0000-0001-1111-1111')}"}

    def tearDown(self):
        self.ms4_main.app.dependency_overrides.clear()
        self.db.close()

    def test_ms4_rbac_matrix_permissions(self):
        # 1. Sin token -> 401 Unauthorized
        self.assertEqual(self.client_ms4.get("/dspace/dashboard-stats").status_code, 401)

        # 2. Dashboard: Académico recibe limited_view=True
        r_dash_acad = self.client_ms4.get("/dspace/dashboard-stats", headers=self.h_acad_a)
        self.assertEqual(r_dash_acad.status_code, 200)
        self.assertTrue(r_dash_acad.json()["limited_view"])
        self.assertEqual(r_dash_acad.json()["total_publicaciones_propias"], 1)

        # 3. Consultar publicaciones y validar propias (Académico solo ve/valida las suyas)
        r_val_acad = self.client_ms4.get("/dspace/validation-records?orcid=0000-0002-2222-2222", headers=self.h_acad_a)
        self.assertEqual(r_val_acad.status_code, 200)
        # Aunque intentó spoofear orcid de B, el servidor fuerza su propio ORCID (A)
        self.assertEqual(len(r_val_acad.json()), 1)
        self.assertEqual(r_val_acad.json()[0]["id"], str(self.prop_a.id))

        # Académico NO puede validar publicación de B (403), pero SÍ la suya (200)
        r_val_b = self.client_ms4.post(f"/dspace/validation-records/{self.prop_b.id}/validate", headers=self.h_acad_a)
        self.assertEqual(r_val_b.status_code, 403)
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
        ms3_main = import_service_module("ms3_auth", "main")
        client_ms3 = TestClient(ms3_main.app)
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


if __name__ == "__main__":
    unittest.main()
