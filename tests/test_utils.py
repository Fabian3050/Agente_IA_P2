import importlib
import os
import secrets
import sys
from sqlalchemy import create_engine

# Clave efímera exclusiva del proceso de pruebas, nunca de producción.
os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["JWT_SECRET_KEY"] = secrets.token_urlsafe(48)
os.environ["JWT_ALGORITHM"] = "HS256"
os.environ["JWT_EXPIRATION_MINUTES"] = "60"

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MICRO_SERVICES_DIR = os.path.join(PROJECT_ROOT, "micro-services")

SCHEMA_TRANSLATE_MAP = {
    "ms1_retrieval": None,
    "ms2_classification": None,
    "ms3_auth": None,
    "ms4_orchestrator": None,
}

_ACTIVE_SERVICE = None
_SERVICE_MODULE_SNAPSHOTS = {}
_SERVICE_LOCAL_PREFIXES = ("models", "services", "api", "clients", "config", "security", "repositories", "main")


def _is_service_local(mod_key: str) -> bool:
    return mod_key in _SERVICE_LOCAL_PREFIXES or mod_key.startswith(tuple(f"{p}." for p in _SERVICE_LOCAL_PREFIXES))


def ensure_service_context(service_name: str) -> str:
    """Cambia sys.path y restaura los módulos cacheados del microservicio sin re-ejecutarlos."""
    global _ACTIVE_SERVICE
    svc_dir = os.path.join(MICRO_SERVICES_DIR, service_name)
    if MICRO_SERVICES_DIR not in sys.path:
        sys.path.insert(0, MICRO_SERVICES_DIR)

    if _ACTIVE_SERVICE != service_name:
        if _ACTIVE_SERVICE is not None:
            _SERVICE_MODULE_SNAPSHOTS[_ACTIVE_SERVICE] = {
                k: sys.modules.pop(k) for k in list(sys.modules.keys()) if _is_service_local(k)
            }
        else:
            for k in list(sys.modules.keys()):
                if _is_service_local(k):
                    sys.modules.pop(k, None)

        if service_name in _SERVICE_MODULE_SNAPSHOTS:
            sys.modules.update(_SERVICE_MODULE_SNAPSHOTS[service_name])

        for p in [os.path.join(MICRO_SERVICES_DIR, s) for s in ("ms1_retrieval", "ms2_classification", "ms3_auth", "ms4_orchestrator")]:
            while p in sys.path:
                sys.path.remove(p)
        sys.path.insert(0, svc_dir)
        _ACTIVE_SERVICE = service_name
    elif svc_dir not in sys.path:
        sys.path.insert(0, svc_dir)
    return svc_dir


def import_service_module(service_name: str, module_name: str):
    ensure_service_context(service_name)
    return importlib.import_module(module_name)


def create_sqlite_test_engine(url: str = "sqlite:///:memory:", **kwargs):
    """Crea un engine SQLite con schema_translate_map para soportar esquemas PostgreSQL en tests."""
    return create_engine(url, **kwargs).execution_options(schema_translate_map=SCHEMA_TRANSLATE_MAP)
