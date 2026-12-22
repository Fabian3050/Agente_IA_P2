"""One-shot privileged database migration, separate from runtime credentials."""
import os
import sys
sys.path.insert(0, "/app")
from sqlalchemy import text
from common.database import engine, init_schemas, Base

SCHEMAS = {"ms1": "ms1_retrieval", "ms2": "ms2_classification", "ms3": "ms3_auth", "ms4": "ms4_orchestrator"}

def main():
    init_schemas()
    passwords = {s: os.environ["DB_" + s.upper() + "_PASSWORD"] for s in SCHEMAS}
    if any(len(p) < 24 for p in passwords.values()) or len(set(passwords.values())) != 4:
        raise RuntimeError("Set four distinct strong database credentials")
    with engine.begin() as conn:
        conn.execute(text("REVOKE CREATE ON SCHEMA public FROM PUBLIC"))
        dbname = conn.execute(text("SELECT current_database()")).scalar_one()
        qdb = conn.dialect.identifier_preparer.quote(dbname)
        conn.execute(text(f"REVOKE CONNECT, TEMPORARY ON DATABASE {qdb} FROM PUBLIC"))
        for short, schema in SCHEMAS.items():
            role = "agente_" + short
            if not conn.execute(text("SELECT 1 FROM pg_roles WHERE rolname=:r"), {"r": role}).first():
                conn.execute(text(f"CREATE ROLE {role} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT"))
            # Format safely on server: quote literal, not string interpolation of secret.
            ddl = conn.execute(text("SELECT format('ALTER ROLE %I PASSWORD %L', :r, :p)"),
                               {"r": role, "p": passwords[short]}).scalar_one()
            conn.exec_driver_sql(ddl)
            conn.execute(text(f"GRANT CONNECT ON DATABASE {qdb} TO {role}"))
            conn.execute(text(f"REVOKE ALL ON SCHEMA {schema} FROM PUBLIC"))
            conn.execute(text(f"GRANT USAGE, CREATE ON SCHEMA {schema} TO {role}"))
            # Existing tables become owned by their service, except audit_log.
            for name, in conn.execute(text("SELECT tablename FROM pg_tables WHERE schemaname=:s"), {"s": schema}):
                ident = conn.dialect.identifier_preparer.quote(name)
                if schema == "ms3_auth" and name == "audit_log":
                    conn.execute(text(f"ALTER TABLE {schema}.{ident} OWNER TO CURRENT_USER"))
                else:
                    conn.execute(text(f"ALTER TABLE {schema}.{ident} OWNER TO {role}"))
        # Cross-schema reads retained for the existing reporting/validation queries.
        for schema in ("ms1_retrieval", "ms2_classification", "ms3_auth"):
            conn.execute(text(f"GRANT USAGE ON SCHEMA {schema} TO agente_ms4"))
    # Load MS3 models using the MS3 image; create/migrate before runtime role starts.
    sys.path.insert(0, "/app")
    import models
    Base.metadata.create_all(bind=engine)
    with engine.begin() as conn:
        for ddl in (
            'ALTER TABLE ms3_auth."user" ADD COLUMN IF NOT EXISTS sub VARCHAR(255)',
            'ALTER TABLE ms3_auth."user" ADD COLUMN IF NOT EXISTS last_login TIMESTAMP',
            'ALTER TABLE ms3_auth."user" ADD COLUMN IF NOT EXISTS approval_status VARCHAR(30) DEFAULT \'APPROVED\' NOT NULL',
            'ALTER TABLE ms3_auth."user" ADD COLUMN IF NOT EXISTS created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP',
            'CREATE UNIQUE INDEX IF NOT EXISTS ix_user_sub ON ms3_auth."user" (sub)',
            'ALTER TABLE ms3_auth.audit_log ADD COLUMN IF NOT EXISTS event_id UUID',
            'CREATE UNIQUE INDEX IF NOT EXISTS ix_audit_event_unique ON ms3_auth.audit_log (event_id)',
            'ALTER TABLE ms3_auth.audit_log DROP CONSTRAINT IF EXISTS ck_audit_log_action',
            """ALTER TABLE ms3_auth.audit_log ADD CONSTRAINT ck_audit_log_action CHECK
            (action IN ('Abrir','Aprobar','Rechazar','Editar','Validar','Invalidar','Exportar',
            'Inicio de sesión','Cierre de sesión','Monitoreo de registros','Crear Usuario',
            'Modificar Usuario','Aprobar Solicitud de Acceso','Rechazar Solicitud de Acceso',
            'Modificar Estado Usuario','Campaña Anual Programada','Campaña Anual Manual','Reencolar','Cargar','Cerrar','Solicitud de Acceso','Enriquecimiento IA')) NOT VALID""",
            """CREATE OR REPLACE FUNCTION ms3_auth.protect_audit_log() RETURNS trigger
            LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'Audit log is append-only'; END; $$""",
            'DROP TRIGGER IF EXISTS audit_no_mutation ON ms3_auth.audit_log',
            'CREATE TRIGGER audit_no_mutation BEFORE UPDATE OR DELETE OR TRUNCATE ON ms3_auth.audit_log FOR EACH STATEMENT EXECUTE FUNCTION ms3_auth.protect_audit_log()',
            'ALTER TABLE ms3_auth.audit_log ENABLE ALWAYS TRIGGER audit_no_mutation',
            'ALTER TABLE ms3_auth.audit_log OWNER TO CURRENT_USER',
            'REVOKE ALL ON ms3_auth.audit_log FROM PUBLIC, agente_ms3, agente_ms4',
            'GRANT SELECT, INSERT ON ms3_auth.audit_log TO agente_ms3',
            'GRANT SELECT (action) ON ms3_auth.audit_log TO agente_ms4',
            'ALTER TABLE ms3_auth."user" OWNER TO agente_ms3',
            'ALTER TABLE ms3_auth.role OWNER TO agente_ms3',
            'ALTER TABLE ms3_auth.auth_session OWNER TO agente_ms3',
        ):
            conn.exec_driver_sql(ddl)
    print("Database security bootstrap completed")
if __name__ == "__main__":
    try:
        main()
    except Exception:
        raise SystemExit("Database bootstrap failed; verify credentials, schema and previous migration state") from None
