"""Standalone PostgreSQL 15 integration check; use only against an isolated DB."""
import os
import uuid

from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL


def role_engine(service):
    return create_engine(URL.create(
        "postgresql+psycopg",
        username="agente_" + service,
        password=os.environ["DB_" + service.upper() + "_PASSWORD"],
        host=os.environ["DB_HOST"],
        port=int(os.environ["DB_PORT"]),
        database=os.environ["DB_NAME"],
    ), hide_parameters=True)


def has_privilege(conn, table, privilege):
    return conn.execute(text(
        "SELECT has_table_privilege(current_user, CAST(:table AS text), CAST(:privilege AS text))"
    ), {"table": table, "privilege": privilege}).scalar_one()


def main():
    for service in ("ms1", "ms2", "ms3", "ms4"):
        engine = role_engine(service)
        try:
            with engine.connect() as conn:
                assert conn.execute(text("SELECT current_user")).scalar_one() == "agente_" + service
                if service == "ms3":
                    assert has_privilege(conn, "ms3_auth.audit_log", "INSERT")
                    for privilege in ("UPDATE", "DELETE", "TRUNCATE"):
                        assert not has_privilege(conn, "ms3_auth.audit_log", privilege)
                if service != "ms4":
                    continue

                # Real table queries under the MS4 runtime credentials.
                for table in ("ms1_retrieval.candidate_match", "ms1_retrieval.external_api_source",
                              "ms2_classification.llm_classification_log"):
                    conn.exec_driver_sql(f"SELECT * FROM {table} LIMIT 1").all()
                    for privilege in ("INSERT", "UPDATE", "DELETE", "TRUNCATE"):
                        assert not has_privilege(conn, table, privilege), (table, privilege)

                category = "ms2_classification.category"
                for privilege in ("SELECT", "INSERT"):
                    assert has_privilege(conn, category, privilege)
                for privilege in ("UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"):
                    assert not has_privilege(conn, category, privilege)
                cat_id = uuid.uuid4()
                conn.execute(text(
                    "INSERT INTO ms2_classification.category (id, code, name, scheme, version) "
                    "VALUES (:id, :code, 'CI test category', 'OCDE', 'v1')"
                ), {"id": cat_id, "code": "ci-" + cat_id.hex})
                assert conn.execute(text(
                    "SELECT id FROM ms2_classification.category WHERE id=:id"
                ), {"id": cat_id}).scalar_one() == cat_id
                # No broad privileges on other schemas, credentials or audit rows.
                assert not has_privilege(conn, 'ms3_auth."user"', "SELECT")
                assert not has_privilege(conn, "ms3_auth.audit_log", "SELECT")
                conn.execute(text("SELECT count(*) FROM ms3_auth.audit_log WHERE action ILIKE :pattern"), {"pattern": "%valid%"}).scalar_one()
                for schema in ("ms1_retrieval", "ms2_classification", "ms3_auth"):
                    assert not conn.execute(text(
                        "SELECT has_schema_privilege(current_user, CAST(:schema AS text), 'CREATE')"
                    ), {"schema": schema}).scalar_one()
                # Exiting without commit rolls back the test category.
        finally:
            engine.dispose()
    print("Verified real cross-schema reads, category insert and denied excessive privileges.")


if __name__ == "__main__":
    main()
