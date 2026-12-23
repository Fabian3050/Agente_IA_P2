"""Explicit cross-schema privileges required by MS4's existing queries.

Apply at bootstrap for previously created tables and after each owning service
creates its tables on a fresh deployment. No grant applies to an entire schema.
"""
from sqlalchemy import text

MS4_TABLE_PRIVILEGES = {
    "ms1_retrieval": {
        "candidate_match": "SELECT",
        "external_api_source": "SELECT",
    },
    "ms2_classification": {
        # The proposal adapter inserts missing normalized catalog entries.
        "category": "SELECT, INSERT",
        "llm_classification_log": "SELECT",
    },
}


def grant_ms4_table_access(conn, schema, *, existing_only=False):
    for table, privileges in MS4_TABLE_PRIVILEGES[schema].items():
        qualified = f"{schema}.{table}"
        if existing_only and conn.execute(
            text("SELECT to_regclass(CAST(:name AS text))"), {"name": qualified}
        ).scalar_one() is None:
            continue
        # Identifiers and privileges come exclusively from the static map.
        conn.exec_driver_sql(f"REVOKE ALL PRIVILEGES ON TABLE {qualified} FROM agente_ms4")
        conn.exec_driver_sql(f"GRANT {privileges} ON TABLE {qualified} TO agente_ms4")
