"""SEG-05: índice de autores institucionales y filtro uniforme de recursos."""
from datetime import datetime, timedelta
from sqlalchemy import and_, false
from models import DSpaceItem, DSpacePublicationAuthor, DSpaceAuthorIndexSnapshot, EnrichmentProposal
from services.publication_identity import normalize_orcid, normalize_person_id

# El índice es una instantánea de DSpace. No autorizar desde snapshots antiguos.
AUTHOR_INDEX_MAX_AGE = timedelta(hours=24)


def scope_publications(query, claims):
    """Filtra antes de contar, paginar, serializar o resolver una propuesta."""
    if claims.get("normalized_role") == "Academico":
        # Usar EXISTS correlacionado incluso en consultas agregadas sin join explícito.
        return query.filter(
            EnrichmentProposal.dspace_item.has(academic_publication_filter_for_item(claims)),
            EnrichmentProposal.is_active.is_(True),
        )
    return query


def academic_publication_filter_for_item(claims):
    orcid = normalize_orcid(claims.get("orcid"))
    if not orcid:
        return false()
    return _author_orcid_exists(orcid)


def _author_orcid_exists(orcid):
    return DSpaceItem.author_identities.any(and_(
        DSpacePublicationAuthor.identity_type == "orcid",
        DSpacePublicationAuthor.identity_value == orcid,
        DSpacePublicationAuthor.verified_at >= datetime.utcnow() - AUTHOR_INDEX_MAX_AGE,
    ))


def filter_by_author_orcid(query, orcid):
    """Filtro opcional para curadores/admin: nunca aplica coincidencia textual."""
    normalized = normalize_orcid(orcid)
    if not normalized:
        return query.filter(false())
    return query.filter(EnrichmentProposal.dspace_item.has(_author_orcid_exists(normalized)))


def linked_person_for_academic(db, item_id, claims):
    orcid = normalize_orcid(claims.get("orcid"))
    if not orcid:
        return None
    entry = db.query(DSpacePublicationAuthor).filter(
        DSpacePublicationAuthor.id_dspace_item == item_id,
        DSpacePublicationAuthor.identity_type == "orcid",
        DSpacePublicationAuthor.identity_value == orcid,
        DSpacePublicationAuthor.verified_at >= datetime.utcnow() - AUTHOR_INDEX_MAX_AGE,
    ).first()
    return entry.source_person_uuid if entry else None


def replace_author_index(db, observed, verified_at, person_orcids=None):
    """Reemplazo atómico tras un escaneo completo y fresco de DSpace.

    No se escribe desde propuestas, payloads HTTP ni datos de caché.
    """
    from sqlalchemy import text

    # Serializa refreshes en PostgreSQL; un scan más antiguo no pisa uno nuevo.
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("LOCK TABLE ms4_orchestrator.dspace_author_index_snapshot "
                        "IN SHARE ROW EXCLUSIVE MODE"))
    snapshot = db.get(DSpaceAuthorIndexSnapshot, 1)
    if snapshot and snapshot.verified_at >= verified_at:
        return 0
    if snapshot:
        snapshot.verified_at = verified_at
    else:
        db.add(DSpaceAuthorIndexSnapshot(id=1, verified_at=verified_at))
    db.query(DSpacePublicationAuthor).delete(synchronize_session=False)
    rows = []
    person_orcids = person_orcids or {}
    for item_id, dspace_uuid in db.query(DSpaceItem.id, DSpaceItem.uuid_dspace):
        identities = observed.get(normalize_person_id(dspace_uuid), ())
        sources = {identity: None for identity in identities}
        for kind, person_uuid in identities:
            if kind == "person" and person_uuid in person_orcids:
                sources.setdefault(("orcid", person_orcids[person_uuid]), person_uuid)
        for (kind, value), linked_person in sorted(sources.items()):
            rows.append({
                "id_dspace_item": item_id,
                "identity_type": kind,
                "identity_value": value,
                "source_person_uuid": linked_person,
                "verified_at": verified_at,
            })
    for offset in range(0, len(rows), 1000):
        db.bulk_insert_mappings(DSpacePublicationAuthor, rows[offset:offset+1000])
    return len(rows)
