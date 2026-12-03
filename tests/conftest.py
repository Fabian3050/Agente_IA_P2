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
