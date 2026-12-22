"""Pruebas aisladas de las políticas backend SEG-04."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import APIRouter, Depends, FastAPI, HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "micro-services"))

from common.rbac import require_admin, require_curator_or_admin, require_roles
from common.route_authorization import (
    ADMIN, CURATION, PUBLIC, ROUTE_POLICIES, validate_route_authorization,
)


class TestRouteAuthorization(unittest.TestCase):
    def setUp(self):
        self.app = FastAPI()
        self.policy = {
            ("GET", "/health"): PUBLIC,
            ("POST", "/admin"): ADMIN,
            ("GET", "/curator"): CURATION,
        }
        self.patch = patch.dict(ROUTE_POLICIES, {"test": self.policy})
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.app.get("/health")(lambda: {"ok": True})

        router = APIRouter(dependencies=[Depends(require_curator_or_admin)])
        router.get("/curator")(lambda: {"ok": True})
        router.post("/admin", dependencies=[Depends(require_admin)])(lambda: {"ok": True})
        self.app.include_router(router)

    def test_matching_routes_and_router_level_permissions(self):
        validate_route_authorization(self.app, "test")

    def test_unclassified_route_denies_start(self):
        self.app.get("/forgotten")(lambda: {})
        with self.assertRaisesRegex(RuntimeError, "Ruta no inventariada"):
            validate_route_authorization(self.app, "test")

    def test_missing_dependency_denies_start(self):
        self.policy[("GET", "/private")] = ADMIN
        self.app.get("/private")(lambda: {})
        with self.assertRaisesRegex(RuntimeError, "Política RBAC incorrecta"):
            validate_route_authorization(self.app, "test")

    def test_overbroad_permission_denies_start(self):
        self.policy[("GET", "/curator")] = ADMIN
        with self.assertRaisesRegex(RuntimeError, "Política RBAC incorrecta"):
            validate_route_authorization(self.app, "test")

    def test_overspecific_permission_denies_start(self):
        self.policy[("POST", "/admin")] = CURATION
        with self.assertRaisesRegex(RuntimeError, "Política RBAC incorrecta"):
            validate_route_authorization(self.app, "test")

    def test_missing_expected_route_denies_start(self):
        self.policy[("GET", "/not-registered")] = ADMIN
        with self.assertRaisesRegex(RuntimeError, "Ruta inventariada ausente"):
            validate_route_authorization(self.app, "test")

    def test_duplicate_route_denies_start(self):
        self.app.post("/admin", dependencies=[Depends(require_admin)])(lambda: {})
        with self.assertRaisesRegex(RuntimeError, "Ruta registrada más de una vez"):
            validate_route_authorization(self.app, "test")

    def test_method_is_part_of_policy(self):
        self.app.delete("/health")(lambda: {})
        with self.assertRaisesRegex(RuntimeError, "Ruta no inventariada"):
            validate_route_authorization(self.app, "test")

    def test_invalid_role_policy_rejected(self):
        for roles in ((), ("Invitado",), ("Admin", "inexistente")):
            with self.subTest(roles=roles), self.assertRaises(ValueError):
                require_roles(*roles)

    def test_authorization_uses_signed_role_not_derived_override(self):
        with self.assertRaises(HTTPException) as ctx:
            require_admin({"role": "Academico", "normalized_role": "Admin"})
        self.assertEqual(ctx.exception.status_code, 403)
        with self.assertRaises(HTTPException) as ctx:
            require_roles("Curador_VRIIC")({"role": "Admin"})
        self.assertEqual(ctx.exception.status_code, 403)


if __name__ == "__main__":
    unittest.main()
