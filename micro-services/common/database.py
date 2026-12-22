import os
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL
from pathlib import Path
from sqlalchemy.orm import sessionmaker, declarative_base
from dotenv import load_dotenv

load_dotenv()

def database_url():
    explicit = os.getenv("DATABASE_URL")
    if explicit:
        return explicit
    password_file = os.getenv("DB_PASSWORD_FILE")
    password = Path(password_file).read_text().strip() if password_file else os.environ.get("DB_PASSWORD")
    if not password or not os.getenv("DB_USER"):
        raise RuntimeError("Configure database credentials")
    return URL.create("postgresql", username=os.environ["DB_USER"], password=password,
                      host=os.getenv("DB_HOST", "localhost"), port=int(os.getenv("DB_PORT", "5432")),
                      database=os.getenv("DB_NAME", "agente_ia"))

DATABASE_URL = database_url()
engine = create_engine(DATABASE_URL, hide_parameters=True, pool_pre_ping=True)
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
    # Administration performs DDL; runtime users cannot create schemas.
    if os.getenv("SERVICE_ID"):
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