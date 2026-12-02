import os
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker, declarative_base
from dotenv import load_dotenv

load_dotenv()

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql://postgres:postgres@localhost:5432/postgres"
)

engine = create_engine(DATABASE_URL)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

MICROSERVICE_SCHEMAS = (
    "ms4_orchestrator",
    "ms1_retrieval",
    "ms2_classification",
    "ms3_auth",
)


def init_schemas(bind_engine=None) -> None:
    """Crea los esquemas lógicos por microservicio cuando el motor es PostgreSQL."""
    target_engine = bind_engine or engine
    if target_engine.dialect.name != "postgresql":
        return
    with target_engine.begin() as conn:
        for schema in MICROSERVICE_SCHEMAS:
            conn.execute(text(f"CREATE SCHEMA IF NOT EXISTS {schema}"))


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()