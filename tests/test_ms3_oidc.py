"""
Suite de Pruebas Unitarias e Integración: OAuth 2.0 / OpenID Connect (OIDC) - MS3 (SEG-02)
Valida:
1. Generación de URL de autorización OAuth 2.0 / OIDC + PKCE (S256) + state + nonce.
2. Generación y verificación criptográfica de JWT de sesión interno (HS256).
3. Validación criptográfica de ID Token (PyJWT + JWKS/Discovery): firma, alg, iss, aud, exp, iat, sub, nonce, azp, email_verified, hd.
4. Protección de flujo OIDC: state, nonce, PKCE, cookie HttpOnly de correlación, códigos de un solo uso y expiración.
5. Validación estricta de redirect_uri y separación de entornos (desarrollo/testing vs producción).
6. Provisión JIT segura sin escalación de privilegios, aprobación administrativa obligatoria e integridad de sub.
7. Inicialización idempotente de usuarios sin sobrescritura de roles ni cuentas predeterminadas en producción.
"""

import os
import sys
import time
import uuid
import hashlib
import base64
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlparse, parse_qs

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from tests.test_utils import create_sqlite_test_engine, import_service_module

_ms3_config_mod = import_service_module("ms3_auth", "config")
auth_config = _ms3_config_mod.auth_config
AuthConfig = _ms3_config_mod.AuthConfig

Base = import_service_module("ms3_auth", "common.database").Base
_ms3_db_mod = import_service_module("ms3_auth", "common.database")
_ms3_models = import_service_module("ms3_auth", "models")
User, Role, AuditLog = _ms3_models.User, _ms3_models.Role, _ms3_models.AuditLog
_ms3_seed_mod = import_service_module("ms3_auth", "services.seed_service")
seed_roles, seed_initial_users = _ms3_seed_mod.seed_roles, _ms3_seed_mod.seed_initial_users
_ms3_oidc = import_service_module("ms3_auth", "services.oidc_service")
OIDCService = _ms3_oidc.OIDCService
_ms3_sec = import_service_module("ms3_auth", "security")
get_current_user, require_role = _ms3_sec.get_current_user, _ms3_sec.require_role
_ms3_main = import_service_module("ms3_auth", "main")
_ms3_auth_router = import_service_module("ms3_auth", "api.auth_router")


def _pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("utf-8").rstrip("=")


class TestMS3OIDC(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rsa_private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.rsa_public_key = cls.rsa_private_key.public_key()
        cls.other_private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def setUp(self):
        self.orig_app_env = auth_config.APP_ENV
        self.orig_mock = auth_config.MOCK_OIDC_ENABLED
        self.orig_issuer = auth_config.OIDC_ISSUER_URL
        self.orig_client_id = auth_config.OIDC_CLIENT_ID
        self.orig_redirect = auth_config.OIDC_REDIRECT_URI
        self.orig_allowed_redirs = auth_config.OIDC_ALLOWED_REDIRECT_URIS
        self.orig_domain = auth_config.OIDC_ALLOWED_DOMAIN

        auth_config.APP_ENV = "testing"
        auth_config.MOCK_OIDC_ENABLED = False
        auth_config.OIDC_ISSUER_URL = "https://accounts.google.com"
        auth_config.OIDC_CLIENT_ID = "agente-ia-dspace-cris"
        auth_config.OIDC_REDIRECT_URI = "http://localhost:5173/"
        auth_config.OIDC_ALLOWED_REDIRECT_URIS = "http://localhost:5173/"
        auth_config.OIDC_ALLOWED_DOMAIN = "usach.cl"

        self.engine = create_sqlite_test_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        Role.metadata.create_all(bind=self.engine)
        self.db = TestingSessionLocal()
        seed_roles(self.db)
        self.oidc = OIDCService()

        # Override DB on ms3_main.app and sync router singleton
        _ms3_main.app.dependency_overrides[_ms3_db_mod.get_db] = lambda: self.db
        _ms3_auth_router.oidc_service = self.oidc
        self.client = TestClient(_ms3_main.app)

    def tearDown(self):
        _ms3_main.app.dependency_overrides.pop(_ms3_db_mod.get_db, None)
        self.db.close()
        Role.metadata.drop_all(bind=self.engine)
        auth_config.APP_ENV = self.orig_app_env
        auth_config.MOCK_OIDC_ENABLED = self.orig_mock
        auth_config.OIDC_ISSUER_URL = self.orig_issuer
        auth_config.OIDC_CLIENT_ID = self.orig_client_id
        auth_config.OIDC_REDIRECT_URI = self.orig_redirect
        auth_config.OIDC_ALLOWED_REDIRECT_URIS = self.orig_allowed_redirs
        auth_config.OIDC_ALLOWED_DOMAIN = self.orig_domain

    def _sign_id_token(self, overrides=None, private_key=None, alg="RS256", kid="test-kid-1"):
        now = int(time.time())
        payload = {
            "iss": "https://accounts.google.com",
            "aud": "agente-ia-dspace-cris",
            "azp": "agente-ia-dspace-cris",
            "sub": "google-sub-12345",
            "email": "aprobado@usach.cl",
            "email_verified": True,
            "hd": "usach.cl",
            "given_name": "Ana",
            "family_name": "Investigadora",
            "iat": now,
            "exp": now + 300,
        }
        if overrides:
            payload.update(overrides)
        return jwt.encode(
            payload,
            private_key or self.rsa_private_key,
            algorithm=alg,
            headers={"kid": kid},
        )

    def _setup_discovery_and_jwks(self, svc: OIDCService):
        discovery_doc = {
            "issuer": "https://accounts.google.com",
            "authorization_endpoint": "https://accounts.google.com/o/oauth2/v2/auth",
            "token_endpoint": "https://oauth2.googleapis.com/token",
            "jwks_uri": "https://www.googleapis.com/oauth2/v3/certs",
            "id_token_signing_alg_values_supported": ["RS256"],
        }
        svc._discovery_cache[svc.issuer_url] = (time.time(), discovery_doc)
        mock_jwk_client = MagicMock()
        mock_jwk_client.get_signing_key_from_jwt.return_value = SimpleNamespace(key=self.rsa_public_key)
        svc._jwk_clients["https://www.googleapis.com/oauth2/v3/certs"] = mock_jwk_client

    # -------------------------------------------------------------------------
    # Pruebas base JWT / RBAC / Autorización
    # -------------------------------------------------------------------------
    def test_oidc_authorization_url_generation(self):
        tx = self.oidc.create_auth_transaction("http://localhost:5173/")
        auth_url = self.oidc.get_authorization_url(
            state=tx["state"],
            redirect_uri=tx["redirect_uri"],
            nonce=tx["nonce"],
            code_challenge=tx["code_challenge"],
            code_challenge_method=tx["code_challenge_method"],
        )
        self.assertIn("response_type=code", auth_url)
        self.assertIn("client_id=", auth_url)
        self.assertIn("openid", auth_url)
        self.assertIn(f"state={tx['state']}", auth_url)
        self.assertIn(f"nonce={tx['nonce']}", auth_url)
        self.assertIn(f"code_challenge={tx['code_challenge']}", auth_url)
        self.assertIn("code_challenge_method=S256", auth_url)
        self.assertIn("hd=usach.cl", auth_url)

    def test_jwt_creation_and_verification(self):
        role_curador = self.db.query(Role).filter(Role.name == "Curador_VRIIC").first()
        user = User(
            id_role=role_curador.id,
            name="Curador",
            last_name="Investigación",
            email="curador@usach.cl",
            orcid="0000-0002-1825-0097",
            dspace_person_id="person-vriic-99",
            is_active=True,
        )
        self.db.add(user)
        self.db.commit()

        token, expires_in = self.oidc.create_session_jwt(user)
        self.assertIsInstance(token, str)
        self.assertGreater(expires_in, 0)

        claims = self.oidc.verify_session_jwt(token)
        self.assertEqual(claims["sub"], str(user.id))
        self.assertEqual(claims["email"], "curador@usach.cl")
        self.assertEqual(claims["role"], "Curador_VRIIC")
        self.assertEqual(claims["iss"], "agente-ia-ms3-auth")

    def test_jwt_invalid_signature_and_expired_rejection(self):
        role_curador = self.db.query(Role).filter(Role.name == "Curador_VRIIC").first()
        user = User(id_role=role_curador.id, name="Curador", last_name="Test", email="test@usach.cl")
        self.db.add(user)
        self.db.commit()

        token, _ = self.oidc.create_session_jwt(user)
        parts = token.split(".")
        with self.assertRaises(ValueError):
            self.oidc.verify_session_jwt(f"{parts[0]}.{parts[1]}.tamperedSignature")

        self.oidc.jwt_expiry_seconds = -10
        expired_token, _ = self.oidc.create_session_jwt(user)
        with self.assertRaises(ValueError):
            self.oidc.verify_session_jwt(expired_token)

    def test_security_dependency_and_rbac_isolation(self):
        role_academico = self.db.query(Role).filter(Role.name == "Academico").first()
        role_curador = self.db.query(Role).filter(Role.name == "Curador_VRIIC").first()
        user_acad = User(id_role=role_academico.id, name="Pedro", last_name="Docente", email="pedro@usach.cl", is_active=True)
        user_cur = User(id_role=role_curador.id, name="Laura", last_name="Curadora", email="laura@usach.cl", is_active=True)
        self.db.add_all([user_acad, user_cur])
        self.db.commit()

        with self.assertRaises(HTTPException) as ctx_401:
            get_current_user(credentials=None, db=self.db)
        self.assertEqual(ctx_401.exception.status_code, 401)

        token, _ = self.oidc.create_session_jwt(user_cur)
        resolved = get_current_user(credentials=HTTPAuthorizationCredentials(scheme="Bearer", credentials=token), db=self.db)
        self.assertEqual(resolved.id, user_cur.id)

        curator_checker = require_role("Curador_VRIIC")
        self.assertEqual(curator_checker(current_user=user_cur).id, user_cur.id)
        with self.assertRaises(HTTPException) as ctx_403:
            curator_checker(current_user=user_acad)
        self.assertEqual(ctx_403.exception.status_code, 403)

    # -------------------------------------------------------------------------
    # 17 Casos de Seguridad OIDC (SEG-02)
    # -------------------------------------------------------------------------
    def test_01_valid_oidc_login_for_approved_user(self):
        """1. Autenticación OIDC válida con usuario aprobado -> Acceso autorizado (200 + JWT)."""
        role_cur = self.db.query(Role).filter(Role.name == "Curador_VRIIC").first()
        approved_user = User(
            id_role=role_cur.id,
            name="Ana",
            last_name="Curadora",
            email="aprobado@usach.cl",
            sub="google-sub-12345",
            is_active=True,
            approval_status="APPROVED",
        )
        self.db.add(approved_user)
        self.db.commit()

        self._setup_discovery_and_jwks(self.oidc)
        login_res = self.client.get("/auth/login?redirect_uri=http://localhost:5173/")
        self.assertEqual(login_res.status_code, 200)
        parsed = parse_qs(urlparse(login_res.json()["authorization_url"]).query)
        state = parsed["state"][0]
        nonce = parsed["nonce"][0]

        id_token = self._sign_id_token({"nonce": nonce})
        with patch.object(self.oidc, "exchange_code_for_tokens", new=AsyncMock(return_value={"id_token": id_token})):
            cb_res = self.client.post(
                "/auth/callback",
                json={"code": "real_code_123", "state": state, "redirect_uri": "http://localhost:5173/"},
            )
        self.assertEqual(cb_res.status_code, 200)
        body = cb_res.json()
        self.assertIn("access_token", body)
        self.assertEqual(body["user"]["role_name"], "Curador_VRIIC")

    def test_02_invalid_id_token_signature_rejected(self):
        """2. ID Token con firma inválida -> Acceso denegado."""
        self._setup_discovery_and_jwks(self.oidc)
        bad_token = self._sign_id_token({"nonce": "n1"}, private_key=self.other_private_key)
        with self.assertRaises(ValueError):
            self.oidc.verify_id_token(bad_token, expected_nonce="n1")

    def test_03_expired_id_token_rejected(self):
        """3. ID Token expirado -> Acceso denegado."""
        self._setup_discovery_and_jwks(self.oidc)
        now = int(time.time())
        expired = self._sign_id_token({"iat": now - 600, "exp": now - 120, "nonce": "n1"})
        with self.assertRaises(ValueError):
            self.oidc.verify_id_token(expired, expected_nonce="n1")

    def test_04_wrong_issuer_or_audience_rejected(self):
        """4. Emisor o audiencia incorrectos -> Acceso denegado."""
        self._setup_discovery_and_jwks(self.oidc)
        bad_iss = self._sign_id_token({"iss": "https://evil.example.com", "nonce": "n1"})
        bad_aud = self._sign_id_token({"aud": "other-client-id", "nonce": "n1"})
        with self.assertRaises(ValueError):
            self.oidc.verify_id_token(bad_iss, expected_nonce="n1")
        with self.assertRaises(ValueError):
            self.oidc.verify_id_token(bad_aud, expected_nonce="n1")

    def test_05_external_or_unverified_email_rejected(self):
        """5. Correo externo o no verificado -> Acceso denegado."""
        self._setup_discovery_and_jwks(self.oidc)
        ext_email = self._sign_id_token({"email": "externo@gmail.com", "hd": "gmail.com", "nonce": "n1"})
        unverified = self._sign_id_token({"email_verified": False, "nonce": "n1"})
        with self.assertRaises(ValueError):
            self.oidc.verify_id_token(ext_email, expected_nonce="n1")
        with self.assertRaises(ValueError):
            self.oidc.verify_id_token(unverified, expected_nonce="n1")

    def test_06_invalid_institutional_hd_rejected(self):
        """6. Dominio institucional (hd) inválido -> Acceso denegado."""
        self._setup_discovery_and_jwks(self.oidc)
        bad_hd = self._sign_id_token({"hd": "otra-universidad.cl", "nonce": "n1"})
        with self.assertRaises(ValueError):
            self.oidc.verify_id_token(bad_hd, expected_nonce="n1")

    def test_07_state_missing_wrong_or_reused_rejected(self):
        """7. state ausente, incorrecto o reutilizado -> Acceso denegado."""
        tx = self.oidc.create_auth_transaction("http://localhost:5173/")
        with self.assertRaises(ValueError):
            self.oidc.consume_auth_transaction(None, tx["tx_binding_id"])
        with self.assertRaises(ValueError):
            self.oidc.consume_auth_transaction("wrong-state", tx["tx_binding_id"])
        # Primer consumo válido
        consumed = self.oidc.consume_auth_transaction(tx["state"], tx["tx_binding_id"])
        self.assertEqual(consumed["nonce"], tx["nonce"])
        # Reutilización -> denegado
        with self.assertRaises(ValueError):
            self.oidc.consume_auth_transaction(tx["state"], tx["tx_binding_id"])

    def test_08_wrong_nonce_rejected(self):
        """8. nonce incorrecto -> Acceso denegado."""
        self._setup_discovery_and_jwks(self.oidc)
        tok = self._sign_id_token({"nonce": "nonce-attacker"})
        with self.assertRaises(ValueError):
            self.oidc.verify_id_token(tok, expected_nonce="nonce-original")

    def test_09_invalid_pkce_rejected(self):
        """9. PKCE inválido -> Acceso denegado."""
        auth_config.MOCK_OIDC_ENABLED = True
        challenge = _pkce_challenge("verifier-correcto-123")
        self.oidc.register_auth_code(
            "code_pkce_1",
            {"email": "aprobado@usach.cl"},
            state="st1",
            nonce="nc1",
            code_challenge=challenge,
            redirect_uri="http://localhost:5173/",
        )
        # Intentar consumir con code_verifier incorrecto
        res = self.oidc.consume_auth_code(
            "code_pkce_1",
            expected_state="st1",
            code_verifier="verifier-incorrecto",
            redirect_uri="http://localhost:5173/",
        )
        self.assertIsNone(res)

    def test_10_expired_or_reused_code_rejected(self):
        """10. Código expirado o reutilizado -> Acceso denegado."""
        auth_config.MOCK_OIDC_ENABLED = True
        self.oidc.register_auth_code("code_once", {"email": "aprobado@usach.cl"})
        self.assertIsNotNone(self.oidc.consume_auth_code("code_once"))
        # Reutilización
        self.assertIsNone(self.oidc.consume_auth_code("code_once"))

        # Expirado (> 5 min)
        self.oidc.register_auth_code("code_old", {"email": "aprobado@usach.cl"})
        self.oidc._pending_auth_codes["code_old"]["created_at"] = time.time() - 400
        self.assertIsNone(self.oidc.consume_auth_code("code_old"))

    def test_11_unauthorized_redirect_uri_rejected(self):
        """11. URI de redirección no autorizada -> Acceso denegado (400)."""
        res = self.client.get("/auth/login?redirect_uri=https://evil.example.com/steal")
        self.assertEqual(res.status_code, 400)

    def test_12_mock_auth_in_production_rejected(self):
        """12. Autenticación simulada en producción -> Acceso denegado (404 + error al iniciar)."""
        auth_config.APP_ENV = "production"
        auth_config.MOCK_OIDC_ENABLED = False
        self.assertEqual(self.client.get("/auth/sso/login").status_code, 404)
        self.assertEqual(self.client.get("/auth/sso/authorize").status_code, 404)
        self.assertEqual(
            self.client.post("/auth/mock-login", json={"email": "admin.vriic@usach.cl"}).status_code,
            404,
        )
        # Intentar habilitar mock en producción debe impedir el arranque
        prod_bad = AuthConfig(APP_ENV="production", MOCK_OIDC_ENABLED=True)
        with self.assertRaises(RuntimeError):
            prod_bad.validate_startup_security()

    def test_13_new_user_registered_as_pending_without_jwt(self):
        """13. Usuario nuevo -> Registro pendiente (Academico, PENDING), sin JWT (403)."""
        self._setup_discovery_and_jwks(self.oidc)
        login_res = self.client.get("/auth/login?redirect_uri=http://localhost:5173/")
        parsed = parse_qs(urlparse(login_res.json()["authorization_url"]).query)
        id_token = self._sign_id_token({
            "sub": "new-google-sub-999",
            "email": "nuevo.docente@usach.cl",
            "nonce": parsed["nonce"][0],
        })
        with patch.object(self.oidc, "exchange_code_for_tokens", new=AsyncMock(return_value={"id_token": id_token})):
            cb_res = self.client.post(
                "/auth/callback",
                json={"code": "real_new_1", "state": parsed["state"][0], "redirect_uri": "http://localhost:5173/"},
            )
        self.assertEqual(cb_res.status_code, 403)
        created = self.db.query(User).filter(User.email == "nuevo.docente@usach.cl").first()
        self.assertIsNotNone(created)
        self.assertEqual(created.role.name, "Academico")
        self.assertEqual(created.approval_status, "PENDING")
        self.assertFalse(created.is_active)

    def test_14_rejected_or_inactive_user_denied(self):
        """14. Usuario rechazado o inactivo -> Acceso denegado (403)."""
        role_acad = self.db.query(Role).filter(Role.name == "Academico").first()
        u_rej = User(
            id_role=role_acad.id,
            name="Rechazado",
            last_name="Test",
            email="rechazado@usach.cl",
            sub="sub-rej",
            is_active=False,
            approval_status="REJECTED",
        )
        self.db.add(u_rej)
        self.db.commit()

        self._setup_discovery_and_jwks(self.oidc)
        login_res = self.client.get("/auth/login?redirect_uri=http://localhost:5173/")
        parsed = parse_qs(urlparse(login_res.json()["authorization_url"]).query)
        id_token = self._sign_id_token({"sub": "sub-rej", "email": "rechazado@usach.cl", "nonce": parsed["nonce"][0]})
        with patch.object(self.oidc, "exchange_code_for_tokens", new=AsyncMock(return_value={"id_token": id_token})):
            cb_res = self.client.post(
                "/auth/callback",
                json={"code": "real_rej", "state": parsed["state"][0], "redirect_uri": "http://localhost:5173/"},
            )
        self.assertEqual(cb_res.status_code, 403)

    def test_15_role_claim_escalation_ignored(self):
        """15. Intento de asignación de rol mediante claims -> Se conserva la política de roles local."""
        claims = {
            "sub": "sub-escalate-1",
            "email": "investigador.escalate@usach.cl",
            "email_verified": True,
            "role": "Admin",
            "roles": ["Admin"],
            "groups": ["vriic-admin"],
        }
        user = self.oidc.provision_user_from_claims(self.db, claims)
        self.assertEqual(user.role.name, "Academico")
        self.assertEqual(user.approval_status, "PENDING")
        self.assertFalse(user.is_active)

    def test_16_different_external_sub_for_linked_account_denied(self):
        """16. Identidad externa distinta de la vinculada -> Acceso denegado."""
        role_acad = self.db.query(Role).filter(Role.name == "Academico").first()
        user = User(
            id_role=role_acad.id,
            name="Real",
            last_name="Owner",
            email="owner@usach.cl",
            sub="real-sub-owner-1",
            is_active=True,
            approval_status="APPROVED",
        )
        self.db.add(user)
        self.db.commit()

        with self.assertRaises(ValueError):
            self.oidc.provision_user_from_claims(self.db, {
                "sub": "hijacker-sub-999",
                "email": "owner@usach.cl",
                "email_verified": True,
            })

    def test_17_seed_restart_preserves_existing_roles_and_no_defaults_in_prod(self):
        """17. Reinicio de MS3 -> Los roles existentes permanecen intactos y sin defaults en producción."""
        role_admin = self.db.query(Role).filter(Role.name == "Admin").first()
        role_acad = self.db.query(Role).filter(Role.name == "Academico").first()

        # Simular usuario sembrado cuyo rol fue cambiado por el Administrador a Academico
        u = User(
            id_role=role_acad.id,
            name="Curador",
            last_name="VRIIC",
            email="curador.vriic@usach.cl",
            sub="usach-seed-curador.vriic@usach.cl",
            is_active=True,
            approval_status="APPROVED",
        )
        self.db.add(u)
        self.db.commit()

        # Re-ejecutar seed en desarrollo: NO debe revertir el rol de curador.vriic@usach.cl
        auth_config.APP_ENV = "development"
        seed_initial_users(self.db)
        self.db.refresh(u)
        self.assertEqual(u.role.name, "Academico")

        # En producción sin INITIAL_ADMIN_EMAIL no debe crear cuentas predeterminadas
        self.db.query(User).delete()
        self.db.commit()
        auth_config.APP_ENV = "production"
        created_prod = seed_initial_users(self.db)
        self.assertEqual(created_prod, 0)
        self.assertEqual(self.db.query(User).count(), 0)
        self.assertIsNotNone(role_admin)


if __name__ == "__main__":
    unittest.main()
