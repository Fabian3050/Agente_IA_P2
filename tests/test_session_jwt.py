"""Pruebas aisladas del perfil JWT interno y de sus dependencias HTTP (SEG-03)."""
import os
import secrets
import sys
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

import jwt
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "micro-services"))

from common.rbac import require_admin, require_curator_or_admin, require_any_authenticated
from common.session_jwt import (
    ALGORITHM, AUDIENCE, ISSUER, REQUIRED_CLAIMS, TOKEN_TYPE,
    JWTConfigurationError, JWTValidationError, issue_session_token,
    validate_jwt_configuration, verify_session_token,
)


class SessionJWTTests(unittest.TestCase):
    def setUp(self):
        self.secret = secrets.token_urlsafe(48)
        self.env = patch.dict(os.environ, {
            "JWT_SECRET_KEY": self.secret,
            "JWT_ALGORITHM": ALGORITHM,
            "JWT_EXPIRATION_MINUTES": "60",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.identity = {"sub": str(uuid.uuid4()), "role": "Admin"}
        self.token, self.ttl = issue_session_token(self.identity)
        self.claims = verify_session_token(self.token)

    def signed(self, changes=None, remove=None, **kwargs):
        claims = dict(self.claims)
        claims.update(changes or {})
        if remove:
            del claims[remove]
        return jwt.encode(
            claims, kwargs.get("key", self.secret),
            algorithm=kwargs.get("algorithm", ALGORITHM),
            headers={"typ": kwargs.get("typ", TOKEN_TYPE)},
        )

    def assert_invalid(self, token):
        with self.assertRaises(JWTValidationError):
            verify_session_token(token)

    def test_valid_claims(self):
        self.assertEqual(self.claims["sub"], self.identity["sub"])
        self.assertEqual(self.claims["iss"], ISSUER)
        self.assertEqual(self.claims["aud"], AUDIENCE)
        self.assertEqual(self.claims["token_use"], "session")
        self.assertEqual(self.ttl, 3600)
        self.assertEqual(self.claims["exp"] - self.claims["iat"], self.ttl)
        self.assertEqual(self.claims["iat"], self.claims["nbf"])
        self.assertEqual(str(uuid.UUID(self.claims["jti"])), self.claims["jti"])

    def test_token_ids_unique(self):
        second, _ = issue_session_token(self.identity)
        self.assertNotEqual(self.claims["jti"], verify_session_token(second)["jti"])

    def test_each_claim_required(self):
        for claim in REQUIRED_CLAIMS:
            with self.subTest(claim=claim):
                self.assert_invalid(self.signed(remove=claim))

    def test_incorrect_signature_and_malformed(self):
        for token in (self.signed(key=secrets.token_urlsafe(48)), "", "invalid",
                      self.token.rsplit(".", 1)[0] + ".invalid"):
            with self.subTest(case=token[:10]):
                self.assert_invalid(token)

    def test_other_algorithm_rejected(self):
        self.assert_invalid(self.signed(algorithm="HS384"))
        self.assert_invalid(self.signed(algorithm="none", key=None))

    def test_wrong_token_profile(self):
        for changes in ({"iss": "other"}, {"aud": "other"},
                        {"aud": [AUDIENCE, "other"]}, {"token_use": "id"},
                        {"sub": "invalid"}, {"jti": "invalid"}):
            with self.subTest(changes=changes):
                self.assert_invalid(self.signed(changes))
        self.assert_invalid(self.signed(typ="JWT"))

    def test_invalid_times(self):
        now = int(time.time())
        for changes in (
            {"iat": now-120, "nbf": now-120, "exp": now-1},
            {"iat": now-120, "nbf": now-120, "exp": now},
            {"iat": now+10, "nbf": now+10, "exp": now+60},
            {"nbf": now+20, "exp": now+60},
            {"nbf": now-10},
            {"exp": now+3601},
            {"iat": str(now)}, {"nbf": float(now)}, {"exp": True},
        ):
            with self.subTest(changes=changes):
                self.assert_invalid(self.signed(changes))

    def test_issue_controls_claims_and_expiry(self):
        token, ttl = issue_session_token(
            {**self.identity, "iss": "other", "aud": "other", "exp": 0,
             "jti": "attacker", "token_use": "id"}, expires_in=30,
        )
        claims = verify_session_token(token)
        self.assertEqual(ttl, 30)
        self.assertEqual(claims["iss"], ISSUER)
        self.assertEqual(claims["aud"], AUDIENCE)
        self.assertEqual(claims["token_use"], "session")
        for duration in (-1, 0, 3601, True, "30"):
            with self.subTest(duration=duration), self.assertRaises(JWTValidationError):
                issue_session_token(self.identity, expires_in=duration)

    def test_missing_or_weak_configuration(self):
        for env in (
            {"JWT_SECRET_KEY": ""},
            {"JWT_SECRET_KEY": "short"},
            {"JWT_SECRET_KEY": "a" * 64},
            {"JWT_ALGORITHM": "none"},
            {"JWT_EXPIRATION_MINUTES": "invalid"},
            {"JWT_EXPIRATION_MINUTES": "0"},
            {"JWT_EXPIRATION_MINUTES": "1441"},
        ):
            with self.subTest(env=list(env)), patch.dict(os.environ, env):
                with self.assertRaises(JWTConfigurationError):
                    validate_jwt_configuration()
                with self.assertRaises(JWTConfigurationError):
                    verify_session_token(self.token)
                with self.assertRaises(JWTConfigurationError):
                    issue_session_token(self.identity)

    def test_configured_duration(self):
        with patch.dict(os.environ, {"JWT_EXPIRATION_MINUTES": "15"}):
            token, ttl = issue_session_token(self.identity)
            self.assertEqual(ttl, 900)
            self.assertEqual(verify_session_token(token)["exp"] -
                             verify_session_token(token)["iat"], 900)
            self.assert_invalid(self.token)

    def test_changed_secret_invalidates_session(self):
        with patch.dict(os.environ, {"JWT_SECRET_KEY": secrets.token_urlsafe(48)}):
            self.assert_invalid(self.token)

    def test_http_status_and_role_matrix(self):
        app = FastAPI()
        for url, dependency in (("/admin", require_admin),
                                ("/curator", require_curator_or_admin),
                                ("/user", require_any_authenticated)):
            app.add_api_route(url, lambda: {"ok": True}, dependencies=[Depends(dependency)])
        with patch("common.session_introspection.check_active_session"), TestClient(app) as client:
            for role, expected in (("Admin", (200, 200, 200)),
                                   ("Curador_VRIIC", (403, 200, 200)),
                                   ("Academico", (403, 403, 200)),
                                   ("Invitado", (403, 403, 403)),
                                   (None, (403, 403, 403))):
                token, _ = issue_session_token({**self.identity, "role": role})
                for url, code in zip(("/admin", "/curator", "/user"), expected):
                    with self.subTest(role=role, url=url):
                        self.assertEqual(client.get(url, headers={
                            "Authorization": f"Bearer {token}"
                        }).status_code, code)
            self.assertEqual(client.get("/admin").status_code, 401)
            response = client.get("/admin", headers={"Authorization": "Bearer invalid"})
            self.assertEqual(response.status_code, 401)
            self.assertEqual(response.headers["WWW-Authenticate"], "Bearer")
            self.assertEqual(response.json()["detail"], "Token inválido o expirado")
            with patch.dict(os.environ, {"JWT_SECRET_KEY": ""}):
                response = client.get("/admin", headers={"Authorization": f"Bearer {self.token}"})
                self.assertEqual(response.status_code, 503)


if __name__ == "__main__":
    unittest.main()
