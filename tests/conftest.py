import pytest
from sqlalchemy.orm import sessionmaker

from tests.test_utils import SCHEMA_TRANSLATE_MAP, create_sqlite_test_engine


@pytest.fixture
def sqlite_engine():
    engine = create_sqlite_test_engine("sqlite:///:memory:")
    yield engine
    engine.dispose()


@pytest.fixture
def db_session(sqlite_engine):
    Session = sessionmaker(autocommit=False, autoflush=False, bind=sqlite_engine)
    session = Session()
    try:
        yield session
    finally:
        session.close()

@pytest.fixture(autouse=True)
def fixture_remote_session_validation(request, monkeypatch):
    # Legacy MS4/MS1 business tests exercise local RBAC using signed fixture JWTs;
    # session lifecycle has its own real MS3 tests and service auth HTTP tests.
    if request.module.__name__.split(".")[-1] in {
        "test_rbac_matrix", "test_integration_v3", "test_dspace_cache_ms4", "test_rejection_exclusion",
    }:
        from common import session_introspection
        monkeypatch.setattr(session_introspection, "check_active_session", lambda token, claims: None)
