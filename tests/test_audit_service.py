import os
import sys
import unittest
from unittest import mock
import uuid
from datetime import datetime
import httpx
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from tests.test_utils import create_sqlite_test_engine, import_service_module

Base = import_service_module("ms3_auth", "common.database").Base
_ms3_models = import_service_module("ms3_auth", "models")
User, Role, AuditLog = _ms3_models.User, _ms3_models.Role, _ms3_models.AuditLog
MS3AuditWorker = import_service_module("ms3_auth", "services.audit_service").MS3AuditWorker
seed_roles = import_service_module("ms3_auth", "services.seed_service").seed_roles


class TestAuditSystem(unittest.TestCase):

    def setUp(self):
        self.engine = create_sqlite_test_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool
        )
        TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        Role.metadata.create_all(bind=self.engine)
        self.db = TestingSessionLocal()
        seed_roles(self.db)
        self.worker = MS3AuditWorker()

        role_curador = self.db.query(Role).filter(Role.name == "Curador_VRIIC").first()
        self.user = User(
            id_role=role_curador.id,
            name="Curador",
            last_name="Auditor",
            email="curador.auditor@usach.cl",
            is_active=True
        )
        self.db.add(self.user)
        self.db.commit()

    def tearDown(self):
        self.db.close()
        Role.metadata.drop_all(bind=self.engine)

    def test_record_login_action(self):
        """Verifica que los inicios de sesión sin item_id se registren correctamente en la bitácora."""
        log = self.worker.record_action(
            db=self.db,
            user_id=self.user.id,
            item_id=None,
            action="Inicio de sesión",
            new_value={"method": "SSO USACH", "email": self.user.email}
        )
        self.assertIsNotNone(log.id)
        self.assertEqual(log.action, "Inicio de sesión")
        self.assertIsNone(log.id_proposal)
        self.assertEqual(log.id_user, self.user.id)

    def test_record_user_creation_action(self):
        """Verifica el registro de creación de usuarios en la bitácora."""
        log = self.worker.record_action(
            db=self.db,
            user_id=self.user.id,
            item_id=None,
            action="Crear Usuario",
            new_value={"email": "nuevo@usach.cl", "role": "Academico"}
        )
        self.assertIsNotNone(log.id)
        self.assertEqual(log.action, "Crear Usuario")
        self.assertIn("email", log.new_value)

    def test_record_validation_and_approval_with_string_item_id(self):
        """Verifica que registros con proposal_id UUID se almacenen y recuperen."""
        prop_uuid = uuid.uuid4()
        log_val = self.worker.record_action(
            db=self.db,
            user_id=self.user.id,
            proposal_id=str(prop_uuid),
            action="Validar",
            new_value={"titulo": "Artículo Científico", "estado": "ENRIQUECIDO"}
        )
        self.assertEqual(log_val.id_proposal, prop_uuid)
        self.assertEqual(log_val.action, "Validar")

        log_app = self.worker.record_action(
            db=self.db,
            user_id=self.user.id,
            proposal_id=str(prop_uuid),
            action="Aprobar",
            new_value={"titulo": "Artículo Científico", "estado": "SINCRONIZADO_DSPACE"}
        )
        self.assertEqual(log_app.id_proposal, prop_uuid)
        self.assertEqual(log_app.action, "Aprobar")

        # Recuperar trazabilidad
        trail = self.worker.get_logs_for_item(self.db, str(prop_uuid))
        self.assertEqual(len(trail), 2)
        actions = [t.action for t in trail]
        self.assertIn("Aprobar", actions)
        self.assertIn("Validar", actions)

    @mock.patch("httpx.Client.post", side_effect=httpx.ConnectError("Connection refused"))
    @mock.patch("httpx.Client.get", side_effect=httpx.ConnectError("Connection refused"))
    def test_ms3_client_resilience(self, mock_get, mock_post):
        """Verifica que MS3Client maneje timeouts o fallos de conexión sin arrojar excepciones no controladas."""
        MS3Client = import_service_module("ms4_orchestrator", "clients.ms_clients").MS3Client
        client = MS3Client()
        res = client.record_audit_sync(
            item_id="999",
            action="Aprobar",
            new_value={"titulo": "Test", "estado": "SINCRONIZADO_DSPACE"}
        )
        self.assertIsNone(res)

        activity = client.get_recent_activity_sync(limit=5)
        self.assertEqual(activity, [])

    def test_ms3_audit_api_router(self):
        """Verifica los endpoints de auditoría de MS3 vía TestClient."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        audit_router = import_service_module("ms3_auth", "api.audit_router").router
        get_db = import_service_module("ms3_auth", "common.database").get_db

        app = FastAPI()
        app.include_router(audit_router)

        def override_get_db():
            try:
                yield self.db
            finally:
                pass

        app.dependency_overrides[get_db] = override_get_db
        test_client = TestClient(app)

        prop_uuid = str(uuid.uuid4())
        # POST /audit/
        payload = {
            "event_id": str(uuid.uuid4()),
            "user_id": str(self.user.id),
            "proposal_id": prop_uuid,
            "action": "Aprobar",
            "new_value": {"titulo": "Paper Test", "estado": "SINCRONIZADO_DSPACE"}
        }
        import secrets
        from unittest.mock import patch
        edge_key = secrets.token_urlsafe(48)
        self.assertEqual(test_client.post("/audit/", json=payload).status_code, 401)
        with patch.dict(os.environ, {"SERVICE_KEY_MS4_MS3": edge_key}):
            res_post = test_client.post("/audit/", json=payload, headers={
                "X-Service-Id": "ms4", "X-Service-Authorization": edge_key,
            })
        self.assertEqual(res_post.status_code, 201)
        data = res_post.json()
        self.assertEqual(data["status"], "recorded")

        create_signed_jwt = import_service_module("ms3_auth", "common.rbac").create_signed_jwt
        role_admin = self.db.query(Role).filter(Role.name == "Admin").first()
        admin = User(
            id_role=role_admin.id, name="Admin", last_name="Prueba",
            email="admin.auditoria@usach.cl", is_active=True, approval_status="APPROVED",
        )
        self.db.add(admin)
        self.db.commit()
        token = create_signed_jwt("Admin", user_id=str(admin.id))
        import_service_module("ms3_auth", "services.session_service").register_session(self.db, admin, token)
        self.db.commit()
        admin_headers = {"Authorization": f"Bearer {token}"}

        # GET /audit/
        res_get = test_client.get("/audit/?limit=10", headers=admin_headers)
        self.assertEqual(res_get.status_code, 200)
        logs = res_get.json()
        self.assertIsInstance(logs, list)
        self.assertTrue(any(l["action"] == "Aprobar" for l in logs))

        # GET /audit/{item_id}
        res_item = test_client.get(f"/audit/{prop_uuid}", headers=admin_headers)
        self.assertEqual(res_item.status_code, 200)
        item_logs = res_item.json()
        self.assertGreaterEqual(len(item_logs), 1)
        self.assertEqual(item_logs[0]["action"], "Aprobar")

    def test_record_action_idempotent_by_event_id(self):
        """Verifica que event_id evite duplicados en AuditLog ante reintentos del Outbox."""
        ev_id = uuid.uuid4()
        prop_id = uuid.uuid4()
        first = self.worker.record_action(
            db=self.db,
            user_id=self.user.id,
            proposal_id=prop_id,
            event_id=ev_id,
            action="Aprobar",
        )
        second = self.worker.record_action(
            db=self.db,
            user_id=self.user.id,
            proposal_id=prop_id,
            event_id=ev_id,
            action="Aprobar",
        )
        self.assertEqual(first.id, second.id)
        count = self.db.query(AuditLog).filter(AuditLog.event_id == ev_id).count()
        self.assertEqual(count, 1)


if __name__ == "__main__":
    unittest.main()
