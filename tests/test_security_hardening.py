"""Security regression tests independent of external infrastructure."""
import io
import os
import secrets
import sys
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch, MagicMock
from tempfile import TemporaryDirectory
import httpx
from fastapi import FastAPI, HTTPException, Depends
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "micro-services"))
from common.service_auth import InternalServiceAuth, service_headers, require_ms4_audit_writer
from common.session_introspection import check_active_session
from common.http_security import configure_http_security
from common.input_security import workbook_path, validate_workbook

class SecurityHardening(unittest.TestCase):
    def setUp(self):
        self.key1, self.key4 = secrets.token_urlsafe(48), secrets.token_urlsafe(48)
        self.cfg = patch.dict(os.environ, {"SERVICE_ID": "ms4", "SERVICE_KEY_MS4_MS3": self.key4,
            "SERVICE_KEY_MS1_MS3": self.key1, "APP_ENV": "production", "CORS_ALLOWED_ORIGINS": "https://app.example"})
        self.cfg.start()
        self.addCleanup(self.cfg.stop)

    def test_internal_only_with_exact_credential_and_scope(self):
        app = FastAPI()
        app.add_middleware(InternalServiceAuth, service="ms3")
        app.post("/auth/introspect")(lambda: {"ok": True})
        app.post("/audit/")(lambda: {"ok": True})
        client = TestClient(app)
        self.assertEqual(client.post("/audit/").status_code, 401)
        self.assertEqual(client.post("/audit/", headers=service_headers("ms3")).status_code, 200)
        self.assertEqual(client.post("/audit/", headers={"X-Service-Id":"ms1","X-Service-Authorization":self.key1}).status_code, 401)
        self.assertEqual(client.post("/auth/introspect", headers={"X-Service-Id":"ms1","X-Service-Authorization":self.key1}).status_code, 200)
        self.assertEqual(client.post("/auth/introspect", headers={"X-Service-Id":"ms1","X-Service-Authorization":self.key4}).status_code, 401)

    def test_audit_dependency_rejects_direct_unauthenticated_actor(self):
        app = FastAPI()
        app.post("/audit/", dependencies=[Depends(require_ms4_audit_writer)])(lambda: {"ok": True})
        client = TestClient(app)
        self.assertEqual(client.post("/audit/").status_code, 401)
        self.assertEqual(client.post("/audit/", headers=service_headers("ms3")).status_code, 200)
        self.assertEqual(client.post("/audit/", headers={"X-Service-Id":"ms1","X-Service-Authorization":self.key1}).status_code, 401)

    def test_introspection_fails_closed(self):
        claims = {"sub":"u", "role":"Admin", "exp":123}
        with patch("common.session_introspection.httpx.Client") as ctor:
            client = ctor.return_value.__enter__.return_value
            client.post.return_value = httpx.Response(200, json={"active":True,"user_id":"u","role":"Admin","exp":123}, request=httpx.Request("POST","http://ms3"))
            check_active_session("test-token", claims)
            for result in ({"active":False}, {"active":True,"user_id":"other","role":"Admin","exp":123}):
                client.post.return_value = httpx.Response(200, json=result, request=httpx.Request("POST","http://ms3"))
                with self.assertRaises(HTTPException) as err:
                    check_active_session("test-token", claims)
                self.assertEqual(err.exception.status_code,401)
            client.post.side_effect = httpx.ConnectError("down")
            with self.assertRaises(HTTPException) as err:
                check_active_session("test-token", claims)
            self.assertEqual(err.exception.status_code,503)

    def test_cors_and_error_redaction(self):
        app = FastAPI()
        configure_http_security(app)
        @app.get("/failure")
        def failure():
            raise HTTPException(500,"internal secret")
        client = TestClient(app)
        for origin, expected in (("https://app.example",200),("https://evil.example",400)):
            res=client.options("/failure",headers={"Origin":origin,"Access-Control-Request-Method":"GET"})
            self.assertEqual(res.status_code,expected)
        self.assertNotIn("internal secret",client.get("/failure").text)

    def test_workbook_path_traversal_and_archive_validation(self):
        with TemporaryDirectory() as directory, patch.dict(os.environ, {"EVALUATION_DIR":directory}):
            self.assertEqual(workbook_path("muestra.xlsx").parent,Path(directory))
            for name in ("../secrets.xlsx","/etc/passwd","foo.exe","a\\b.xlsx","x\r\n.xlsx"):
                with self.assertRaises(HTTPException):
                    workbook_path(name)
        with self.assertRaises(HTTPException):
            validate_workbook(b"not a workbook")
        archive=io.BytesIO()
        with zipfile.ZipFile(archive,"w") as z:
            z.writestr("[Content_Types].xml","")
            z.writestr("xl/workbook.xml","")
        validate_workbook(archive.getvalue())
