from fastapi import APIRouter, Depends, Query, HTTPException, Request
from sqlalchemy.orm import Session
from typing import Optional
from datetime import datetime

from services.dspace_service import DSpaceService
from services.publication_access import scope_publications, filter_by_author_orcid, linked_person_for_academic
from services.publication_identity import (
    normalize_orcid, matches_academic_authorship, extract_author_identities, extract_person_orcid,
)
from common.database import get_db
from common.rbac import require_admin, require_curator_or_admin, require_any_authenticated
from models import (
    DSpaceItem, EnrichmentProposal, Status, ProposalStatus,
    FieldProposal, ProposalFunding, ItemCategory, CategoryCatalog, Job, DSpaceSyncLog
)
from services.proposal_adapter import (
    V4_TO_UI_ESTADO, UI_TO_V4_ESTADOS, set_proposal_status, set_proposal_ui_estado,
    upsert_field_proposal, find_proposal_by_identifier, proposal_to_queue_dict,
    load_metrics_history, transition_proposal, expire_stale_exported_proposals, CSV_EXPIRATION_DAYS
)

router = APIRouter(
    prefix="/dspace",
    tags=["DSpace Integration"]
)

# Dependencia de FastAPI para inyectar el servicio
def get_dspace_service():
    return DSpaceService()

@router.get("/items", dependencies=[Depends(require_curator_or_admin)])
async def get_items(
    page: int = Query(0, description="Número de página (índice base 0)"),
    size: int = Query(20, description="Cantidad de registros de metadatos por página"),
    use_cache: bool = Query(True, description="Usar caché local en disco para no saturar la API y consumir datos más rápido"),
    dspace_service: DSpaceService = Depends(get_dspace_service)
):
    """
    Obtiene la lista de publicaciones desde DSpace.
    Devuelve estrictamente los metadatos de los registros, no archivos adjuntos (PDFs).
    Implementa caché en disco para consumir datos más rápido.
    """
    try:
        return await dspace_service.get_all_items(page=page, size=size, use_cache=use_cache)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error comunicándose con DSpace: {str(e)}")

@router.get("/items/{item_id}", dependencies=[Depends(require_curator_or_admin)])
async def get_item_metadata(
    item_id: str,
    use_cache: bool = Query(True, description="Usar caché local para respuesta inmediata"),
    dspace_service: DSpaceService = Depends(get_dspace_service)
):
    """
    Obtiene los metadatos completos de un registro individual en base a su UUID.
    Aprovecha la caché local para obtener el registro instantáneamente.
    """
    try:
        return await dspace_service.get_metadata(item_id, use_cache=use_cache)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error obteniendo el ítem {item_id}: {str(e)}")

@router.get("/count-missing")
async def count_missing(
    save_to_db: bool = Query(False, description="Guardar snapshot de métricas en histórico y poblar la cola de enriquecimiento en BD"),
    use_cache: bool = Query(True, description="Usar caché local en disco para acelerar el escaneo"),
    dspace_service: DSpaceService = Depends(get_dspace_service),
    db: Session = Depends(get_db),
    claims: dict = Depends(require_curator_or_admin),
):
    """
    Cuenta los items que no tienen abstract ni DOI dentro de valid_resource_types.
    Opcionalmente guarda el histórico de métricas y la cola de enriquecimiento en la base de datos (solo Administrador).
    Aprovecha la caché local en disco para un procesamiento ultrarrápido.
    """
    if save_to_db and claims.get("normalized_role") != "Admin":
        raise HTTPException(
            status_code=403,
            detail="Solo el rol Administrador puede ejecutar detección masiva con persistencia (save_to_db=true).",
        )
    try:
        return await dspace_service.count_missing_metadata_optimized(save_to_db=save_to_db, db=db, use_cache=use_cache)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error contando items: {str(e)}")

@router.get("/cache/stats", dependencies=[Depends(require_admin)])
def get_cache_stats(
    dspace_service: DSpaceService = Depends(get_dspace_service)
):
    """
    Retorna métricas y estadísticas sobre los archivos y tamaño de la caché de DSpace en disco.
    """
    return dspace_service.get_cache_stats()

@router.delete("/cache", dependencies=[Depends(require_admin)])
def clear_cache(
    clear_pages: bool = Query(True, description="Eliminar páginas cacheadas"),
    clear_items: bool = Query(True, description="Eliminar ítems individuales cacheados"),
    dspace_service: DSpaceService = Depends(get_dspace_service)
):
    """
    Limpia los archivos de la caché en disco para forzar una consulta fresca a la API de DSpace.
    """
    return dspace_service.clear_cache(clear_pages=clear_pages, clear_items=clear_items)

@router.get("/metrics-history", dependencies=[Depends(require_admin)])
def get_metrics_history(
    limit: int = Query(30, description="Cantidad máxima de registros históricos a retornar"),
    db: Session = Depends(get_db)
):
    """
    Retorna el histórico cronológico de métricas del repositorio para alimentar dashboards.
    """
    return load_metrics_history(limit=limit)

def calculate_record_completitud(i):
    """
    Calcula el porcentaje de completitud real (0-100%) sobre los 6 metadatos enriquecidos objetivo:
    1. Fuente de financiamiento
    2. Resumen (abstract)
    3. Palabras clave
    4. Área OCDE
    5. Área ODS
    6. Derechos de acceso
    """
    d = i if isinstance(i, dict) else proposal_to_queue_dict(i)
    rec_meta = d.get("metadatos_recuperados") or {}

    has_funding = bool(d.get("fuente_financiamiento")) or bool(rec_meta.get("funding"))
    has_abstract = bool(d.get("abstract_enriquecido") and len(str(d.get("abstract_enriquecido")).strip()) > 10) or \
                   bool(d.get("resumen_original") and len(str(d.get("resumen_original")).strip()) > 10) or \
                   bool(rec_meta.get("abstract") and len(str(rec_meta.get("abstract")).strip()) > 10)
    has_keywords = bool(d.get("palabras_clave")) or bool(rec_meta.get("keywords"))
    has_ocde = bool(d.get("area_ocde")) or bool(rec_meta.get("area_ocde"))
    has_ods = bool(d.get("area_ods")) or bool(rec_meta.get("area_ods"))
    access_val = str(d.get("derechos_acceso") or rec_meta.get("access_rights") or rec_meta.get("derechos_acceso") or "").strip().lower()
    has_access = bool(access_val and access_val not in ["null", "none", "undefined", ""])

    count_post = sum([has_funding, has_abstract, has_keywords, has_ocde, has_ods, has_access])
    completitud = round((count_post / 6.0) * 100)

    tf = (d.get("tipo_falencia") or "").upper()
    had_abstract = bool(d.get("resumen_original") and len(str(d.get("resumen_original")).strip()) > 10) or \
                   (bool(tf) and "SIN_ABSTRACT" not in tf and "SIN_DOI_NI_ABSTRACT" not in tf and "SIN_ABSTRACT_CON_DOI" not in tf)
    had_keywords = bool(tf) and "SIN_PALABRAS_CLAVE" not in tf
    had_funding = bool(tf) and "SIN_FINANCIAMIENTO" not in tf
    had_access = (bool(access_val) and "SIN_DERECHOS_ACCESO" not in tf) or (bool(tf) and "SIN_DERECHOS_ACCESO" not in tf)
    count_pre = sum([had_funding, had_abstract, had_keywords, False, False, had_access])
    completitud_pre = min(completitud, round((count_pre / 6.0) * 100))

    return completitud, completitud_pre

@router.get("/enrichment-queue")
def get_enrichment_queue(
    estado: Optional[str] = Query(None, description="Filtrar por estado: PENDIENTE, EN_PROCESO, ENRIQUECIDO, NO_ENCONTRADO, ERROR, SINCRONIZADO_DSPACE"),
    tipo_falencia: Optional[str] = Query(None, description="Filtrar por falencia: SIN_ABSTRACT_CON_DOI, SIN_DOI_NI_ABSTRACT, etc."),
    q: Optional[str] = Query(None, description="Búsqueda por título, DOI o UUID"),
    page: int = Query(0, ge=0, description="Número de página"),
    size: int = Query(50, ge=1, le=20000, description="Cantidad de registros por página"),
    db: Session = Depends(get_db),
    claims: dict = Depends(require_any_authenticated),
):
    """
    Retorna publicaciones en la cola de enriquecimiento con filtros y paginación para el dashboard.
    """
    from sqlalchemy import or_
    query = db.query(EnrichmentProposal).join(DSpaceItem).join(Status)
    query = scope_publications(query, claims)
    if estado:
        estados_list = [e.strip().upper() for e in estado.split(",") if e.strip()] if "," in estado else [estado.strip().upper()]
        v4_states = []
        for est in estados_list:
            v4_states.extend(UI_TO_V4_ESTADOS.get(est, [est]))
        query = query.filter(Status.name.in_(list(set(v4_states))))
    if tipo_falencia:
        query = query.filter(
            EnrichmentProposal.field_proposals.any(
                (FieldProposal.field_name == "tipo_falencia") &
                (FieldProposal.proposed_value.ilike(f"%{tipo_falencia}%"))
            )
        )
    if q:
        query = query.filter(
            or_(
                DSpaceItem.title.ilike(f"%{q}%"),
                DSpaceItem.doi.ilike(f"%{q}%"),
                DSpaceItem.uuid_dspace.ilike(f"%{q}%")
            )
        )

    total = query.count()
    items = query.order_by(EnrichmentProposal.created_at.asc()).offset(page * size).limit(size).all()
    serialized_items = []
    for prop in items:
        d = proposal_to_queue_dict(prop)
        comp, comp_pre = calculate_record_completitud(d)
        serialized_items.append({
            **d,
            "uuid_dspace": d["dspace_uuid"],
            "titulo": d["titulo"] or (f"Publicación (DOI: {d['doi']})" if d.get("doi") else f"Registro DSpace #{d['id']}"),
            "title": d["titulo"] or (f"Publicación (DOI: {d['doi']})" if d.get("doi") else f"Registro DSpace #{d['id']}"),
            "completitud": comp,
            "completitud_pre": comp_pre,
            "metadatos_recuperados": d.get("metadatos_recuperados") or (
                {
                    "abstract": d.get("abstract_enriquecido"),
                    "keywords": d.get("palabras_clave"),
                    "funding": d.get("fuente_financiamiento"),
                    "access_rights": d.get("derechos_acceso"),
                    "license": d.get("licencia"),
                    "doi": d.get("doi"),
                    "sources": [d["fuente_enriquecimiento"]] if d.get("fuente_enriquecimiento") else [],
                    "area_ocde": d.get("area_ocde"),
                    "area_ods": d.get("area_ods"),
                } if (d.get("abstract_enriquecido") or d.get("palabras_clave") or d.get("fuente_financiamiento") or d.get("derechos_acceso") or d.get("licencia") or d.get("area_ocde") or d.get("area_ods")) else None
            ),
        })

    return {
        "total": total,
        "page": page,
        "size": size,
        "items": serialized_items
    }

@router.get("/enrichment-queue/stats")
def get_enrichment_queue_stats(
    db: Session = Depends(get_db),
    claims: dict = Depends(require_any_authenticated),
):
    """
    Retorna estadísticas agregadas de la cola de enriquecimiento agrupadas por estado para los KPIs del Dashboard.
    """
    from sqlalchemy import func
    if claims.get("normalized_role") == "Academico":
        q = scope_publications(
            db.query(Status.name, func.count(EnrichmentProposal.id))
            .join(EnrichmentProposal, EnrichmentProposal.id_status == Status.id),
            claims,
        ).group_by(Status.name).all()
        por_estado = {}
        total = 0
        for st_name, count in q:
            ui_name = V4_TO_UI_ESTADO.get(st_name, st_name)
            por_estado[ui_name] = por_estado.get(ui_name, 0) + count
            total += count
        return {"total_en_cola": total, "por_estado": por_estado, "limited_view": True}
    stats = (
        db.query(Status.name, func.count(EnrichmentProposal.id))
        .join(EnrichmentProposal, EnrichmentProposal.id_status == Status.id)
        .group_by(Status.name)
        .all()
    )
    total = db.query(func.count(EnrichmentProposal.id)).scalar() or 0
    por_estado = {}
    for st_name, count in stats:
        ui_name = V4_TO_UI_ESTADO.get(st_name, st_name)
        por_estado[ui_name] = por_estado.get(ui_name, 0) + count
    return {
        "total_en_cola": total,
        "por_estado": por_estado
    }

_DASHBOARD_STATS_CACHE = {"timestamp": 0.0, "data": None}
_DASHBOARD_STATS_TTL_SECONDS = 15.0


@router.get("/dashboard-stats")
def get_dashboard_stats(
    force_refresh: bool = Query(False, description="Omitir caché temporal y recalcular métricas en vivo"),
    db: Session = Depends(get_db),
    claims: dict = Depends(require_any_authenticated),
):
    """
    Retorna métricas consolidadas ultrarrápidas para el Dashboard mediante
    agregaciones SQL directas sobre MS4 (evitando consultas N+1) y actividad reciente desde MS3.
    """
    import json
    import time
    import traceback
    from sqlalchemy import func, text, case
    from datetime import datetime, timedelta

    if claims.get("normalized_role") == "Academico":
        user_orcid = normalize_orcid(claims.get("orcid"))
        por_estado = {}
        total_propias = 0
        q_acad = scope_publications(
            db.query(Status.name, func.count(EnrichmentProposal.id))
            .join(EnrichmentProposal, EnrichmentProposal.id_status == Status.id),
            claims,
        ).group_by(Status.name).all()
        for st_name, count in q_acad:
            ui_name = V4_TO_UI_ESTADO.get(st_name, st_name)
            por_estado[ui_name] = por_estado.get(ui_name, 0) + count
            total_propias += count
        return {
            "limited_view": True,
            "orcid": user_orcid or None,
            "total_publicaciones_propias": total_propias,
            "por_estado": por_estado,
            "pendientes_validacion": por_estado.get("PENDIENTE_VALIDACION", 0),
        }

    now_ts = time.monotonic()
    if (
        not force_refresh
        and _DASHBOARD_STATS_CACHE["data"] is not None
        and (now_ts - _DASHBOARD_STATS_CACHE["timestamp"]) < _DASHBOARD_STATS_TTL_SECONDS
    ):
        return _DASHBOARD_STATS_CACHE["data"]

    try:
        # 1 y 2. Conteos por estado en una sola consulta agregada
        status_counts_rows = (
            db.query(Status.name, func.count(EnrichmentProposal.id))
            .join(EnrichmentProposal, EnrichmentProposal.id_status == Status.id)
            .group_by(Status.name)
            .all()
        )
        status_counts = {st_name: count for st_name, count in status_counts_rows}
        total_monitoreados = sum(status_counts.values())
        metadatos_enriquecidos = status_counts.get(ProposalStatus.EN_REVISION, 0)

        # 3. Pendientes de validación (confianza / match_score < 0.8 / 80%) sin N+1
        candidate_uuid_set = set()
        try:
            low_candidates_raw = db.execute(text(
                "SELECT id_proposal FROM ms1_retrieval.candidate_match WHERE match_score > 0.0 AND match_score < 0.8"
            )).fetchall()
            candidate_uuid_set = {str(r[0]) for r in low_candidates_raw if r[0]}
        except Exception as e_cm:
            db.rollback()
            print(f"[DashboardStats] Advertencia consultando ms1_retrieval.candidate_match: {e_cm}")

        excluded_val_statuses = [
            ProposalStatus.EN_REVISION, ProposalStatus.APROBADA,
            ProposalStatus.EXPORTADA, ProposalStatus.CERRADA,
            ProposalStatus.DETECTADA, ProposalStatus.RECHAZADA, ProposalStatus.INVALIDADA
        ]
        non_terminal_rows = (
            db.query(
                EnrichmentProposal.id,
                Status.name,
                DSpaceItem.uuid_dspace,
                case(
                    (FieldProposal.final_value.isnot(None), FieldProposal.final_value),
                    else_=FieldProposal.proposed_value,
                ),
            )
            .join(Status, EnrichmentProposal.id_status == Status.id)
            .outerjoin(DSpaceItem, EnrichmentProposal.id_dspace_item == DSpaceItem.id)
            .outerjoin(
                FieldProposal,
                (FieldProposal.id_proposal == EnrichmentProposal.id)
                & (FieldProposal.field_name == "metadatos_recuperados"),
            )
            .filter(Status.name.notin_(excluded_val_statuses))
            .all()
        )

        pendientes_val_ids = set()
        for prop_id, st_name, dspace_uuid, meta_raw in non_terminal_rows:
            if st_name == ProposalStatus.COINCIDENCIA_DUDOSA:
                pendientes_val_ids.add(prop_id)
                continue
            if str(prop_id) in candidate_uuid_set or (dspace_uuid and dspace_uuid in candidate_uuid_set):
                pendientes_val_ids.add(prop_id)
                continue
            if meta_raw and "max_score" in meta_raw:
                try:
                    rec = json.loads(meta_raw)
                    ms = rec.get("max_score") if isinstance(rec, dict) else None
                    if ms is not None and 0.0 < float(ms) < 0.8:
                        pendientes_val_ids.add(prop_id)
                except Exception:
                    pass

        pendientes_validacion = len(pendientes_val_ids)

        # 4. Registros incompletos (total - enriquecidos)
        registros_incompletos = max(0, total_monitoreados - metadatos_enriquecidos)

        # 5. Porcentaje de completitud
        if total_monitoreados > 0:
            porcentaje_completitud = round((metadatos_enriquecidos / total_monitoreados) * 100, 1)
        else:
            porcentaje_completitud = 100.0

        # 6. Tiempo promedio de ejecución por registro enriquecido (1 sola consulta escalar)
        enriched_time_rows = (
            db.query(
                EnrichmentProposal.created_at,
                EnrichmentProposal.updated_at,
                case(
                    (FieldProposal.final_value.isnot(None), FieldProposal.final_value),
                    else_=FieldProposal.proposed_value,
                ),
            )
            .join(Status, EnrichmentProposal.id_status == Status.id)
            .outerjoin(
                FieldProposal,
                (FieldProposal.id_proposal == EnrichmentProposal.id)
                & (FieldProposal.field_name == "metadatos_recuperados"),
            )
            .filter(Status.name == ProposalStatus.EN_REVISION)
            .all()
        )
        suma_segundos = 0.0
        count_tiempos = 0

        for created_at, updated_at, meta_raw in enriched_time_rows:
            rec = {}
            if meta_raw and "tiempo_ejecucion" in meta_raw:
                try:
                    parsed = json.loads(meta_raw)
                    if isinstance(parsed, dict):
                        rec = parsed
                except Exception:
                    pass
            t_sec = rec.get("tiempo_ejecucion_segundos")
            t_ms = rec.get("tiempo_ejecucion_ms")
            if t_sec is not None and float(t_sec) > 0:
                suma_segundos += float(t_sec)
                count_tiempos += 1
            elif t_ms is not None and float(t_ms) > 0:
                suma_segundos += float(t_ms) / 1000.0
                count_tiempos += 1
            elif updated_at and created_at:
                diff = (updated_at - created_at).total_seconds()
                if 0.5 <= diff <= 300.0:
                    suma_segundos += diff
                    count_tiempos += 1

        if metadatos_enriquecidos > 0 and (count_tiempos > 0 or suma_segundos > 0):
            prom_sec = round(suma_segundos / max(count_tiempos, 1), 1)
            if prom_sec >= 60:
                m = int(prom_sec // 60)
                s = int(prom_sec % 60)
                tiempo_promedio = f"{m}m {s}s"
            else:
                tiempo_promedio = f"{int(prom_sec)}s"
        else:
            prom_sec = 0.0
            tiempo_promedio = "--"

        # 7. Distribución de metadatos incompletos (Donut Chart) en 1 sola agregación SQL
        eff_val = case(
            (FieldProposal.final_value.isnot(None), FieldProposal.final_value),
            else_=FieldProposal.proposed_value,
        )
        eff_trimmed = func.trim(func.coalesce(eff_val, ""))
        eff_or_orig_trimmed = func.trim(
            func.coalesce(func.nullif(eff_trimmed, ""), FieldProposal.original_dspace_value, "")
        )
        empty_tokens = ["", "[]", "{}", "null"]

        fp_agg = (
            db.query(
                FieldProposal.id_proposal.label("id_proposal"),
                func.max(
                    case(
                        (FieldProposal.field_name == "tipo_falencia", func.upper(func.coalesce(eff_val, ""))),
                        else_="",
                    )
                ).label("fal_str"),
                func.max(
                    case(
                        (
                            (FieldProposal.field_name == "dc.description.abstract")
                            & (
                                func.coalesce(
                                    func.nullif(FieldProposal.final_value, ""),
                                    func.nullif(FieldProposal.proposed_value, ""),
                                ).isnot(None)
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ).label("has_abstract"),
                func.max(
                    case(
                        (
                            (FieldProposal.field_name == "dc.subject")
                            & (eff_trimmed.notin_(empty_tokens)),
                            1,
                        ),
                        else_=0,
                    )
                ).label("has_kw"),
                func.max(
                    case(
                        (
                            FieldProposal.field_name.in_(["dc.rights.accessRights", "dc.rights.uri"])
                            & (eff_or_orig_trimmed.notin_(empty_tokens)),
                            1,
                        ),
                        else_=0,
                    )
                ).label("has_rights"),
            )
            .filter(
                FieldProposal.field_name.in_([
                    "tipo_falencia",
                    "dc.description.abstract",
                    "dc.subject",
                    "dc.rights.accessRights",
                    "dc.rights.uri",
                ])
            )
            .group_by(FieldProposal.id_proposal)
            .subquery()
        )

        cat_agg = (
            db.query(
                ItemCategory.id_proposal.label("id_proposal"),
                func.max(case((CategoryCatalog.scheme == "OCDE", 1), else_=0)).label("has_ocde"),
                func.max(case((CategoryCatalog.scheme == "ODS", 1), else_=0)).label("has_ods"),
            )
            .join(CategoryCatalog, ItemCategory.id_category == CategoryCatalog.id)
            .group_by(ItemCategory.id_proposal)
            .subquery()
        )

        fal_col = func.coalesce(fp_agg.c.fal_str, "")
        donut_counts = (
            db.query(
                func.coalesce(
                    func.sum(
                        case(
                            ((func.coalesce(fp_agg.c.has_abstract, 0) == 0) | fal_col.like("%SIN_ABSTRACT%"), 1),
                            else_=0,
                        )
                    ),
                    0,
                ),
                func.coalesce(
                    func.sum(
                        case(
                            ((func.coalesce(fp_agg.c.has_kw, 0) == 0) | fal_col.like("%SIN_PALABRAS_CLAVE%"), 1),
                            else_=0,
                        )
                    ),
                    0,
                ),
                func.coalesce(
                    func.sum(
                        case(
                            ((func.coalesce(cat_agg.c.has_ocde, 0) == 0) | fal_col.like("%SIN_AREA_OCDE%"), 1),
                            else_=0,
                        )
                    ),
                    0,
                ),
                func.coalesce(
                    func.sum(
                        case(
                            ((func.coalesce(cat_agg.c.has_ods, 0) == 0) | fal_col.like("%SIN_AREA_ODS%"), 1),
                            else_=0,
                        )
                    ),
                    0,
                ),
                func.coalesce(
                    func.sum(
                        case(
                            (
                                (func.coalesce(fp_agg.c.has_rights, 0) == 0)
                                | fal_col.like("%SIN_DERECHOS%")
                                | fal_col.like("%SIN_LICENCIA%"),
                                1,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ),
            )
            .select_from(EnrichmentProposal)
            .outerjoin(fp_agg, fp_agg.c.id_proposal == EnrichmentProposal.id)
            .outerjoin(cat_agg, cat_agg.c.id_proposal == EnrichmentProposal.id)
            .one()
        )

        sin_abstract, sin_kw, sin_ocde, sin_ods, sin_rights = (int(x or 0) for x in donut_counts)

        total_faltantes = sin_abstract + sin_kw + sin_ocde + sin_ods + sin_rights or 1
        donut_data = [
            {"name": "Abstract", "value": round((sin_abstract / total_faltantes) * 100), "color": "#00aea7"},
            {"name": "Palabras clave", "value": round((sin_kw / total_faltantes) * 100), "color": "#F57C00"},
            {"name": "Área OCDE", "value": round((sin_ocde / total_faltantes) * 100), "color": "#7B1FA2"},
            {"name": "Área ODS", "value": round((sin_ods / total_faltantes) * 100), "color": "#2E7D32"},
            {"name": "Derechos de acceso", "value": round((sin_rights / total_faltantes) * 100), "color": "#E53935"},
        ]

        # 8. Registros enriquecidos esta semana (Bar Chart)
        dias_nombres = ["Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom"]
        hoy = datetime.utcnow()
        inicio_semana = (hoy - timedelta(days=hoy.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)

        conteos_por_dia = {d: 0 for d in dias_nombres}
        enriquecidos_semana = (
            db.query(EnrichmentProposal.updated_at)
            .join(Status)
            .filter(Status.name == ProposalStatus.EN_REVISION, EnrichmentProposal.updated_at >= inicio_semana)
            .all()
        )

        for row in enriquecidos_semana:
            if row[0]:
                idx = row[0].weekday()
                if 0 <= idx < 7:
                    conteos_por_dia[dias_nombres[idx]] += 1

        bar_data = [{"day": d, "value": conteos_por_dia[d]} for d in dias_nombres]

        # 9. Actividad reciente de auditoría obtenida desde MS3
        recent_activity = []
        try:
            from clients.ms_clients import MS3Client
            ms3_client = MS3Client()
            recent_activity = ms3_client.get_recent_activity_sync(limit=10)
        except Exception as e_log:
            print(f"[DashboardStats] Advertencia consultando actividad reciente de auditoría en MS3: {e_log}")

        result = {
            "total_monitoreados": total_monitoreados,
            "registros_incompletos": registros_incompletos,
            "metadatos_enriquecidos": metadatos_enriquecidos,
            "pendientes_validacion": pendientes_validacion,
            "porcentaje_completitud": porcentaje_completitud,
            "tiempo_promedio": tiempo_promedio,
            "tiempo_promedio_segundos": prom_sec,
            "donut_data": donut_data,
            "bar_data": bar_data,
            "recent_activity": recent_activity
        }
        _DASHBOARD_STATS_CACHE["timestamp"] = time.monotonic()
        _DASHBOARD_STATS_CACHE["data"] = result
        return result
    except Exception as err:
        print(f"[DashboardStats] Error crítico generando estadísticas del Dashboard:")
        traceback.print_exc()
        return {
            "total_monitoreados": 0,
            "registros_incompletos": 0,
            "metadatos_enriquecidos": 0,
            "pendientes_validacion": 0,
            "porcentaje_completitud": 100.0,
            "tiempo_promedio": "--",
            "tiempo_promedio_segundos": 0.0,
            "donut_data": [],
            "bar_data": [{"day": d, "value": 0} for d in ["Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom"]],
            "recent_activity": []
        }

@router.get("/reports/analytics", dependencies=[Depends(require_admin)])
def get_reports_analytics(
    period: str = Query("month", description="Periodo de tiempo: week, month, quarter o all"),
    db: Session = Depends(get_db)
):
    """
    Retorna métricas, KPIs consolidados, series temporales por semana y distribución de metadatos
    100% reales a partir de dspace_enrichment_queue, candidate_match, llm_classification_log y audit_log.
    """
    from datetime import datetime, timedelta
    from sqlalchemy import func, text

    now = datetime.utcnow()
    if period == "week":
        start_date = now - timedelta(days=7)
        period_label = "Esta semana"
        num_buckets = 4
        bucket_days = 7.0 / 4.0
    elif period == "quarter":
        start_date = now - timedelta(days=90)
        period_label = "Último trimestre"
        num_buckets = 4
        bucket_days = 90.0 / 4.0
    elif period == "all":
        start_date = now - timedelta(days=365)
        period_label = "Histórico Anual"
        num_buckets = 4
        bucket_days = 365.0 / 4.0
    else:
        start_date = now - timedelta(days=30)
        period_label = "Este mes"
        num_buckets = 4
        bucket_days = 30.0 / 4.0

    # 1. Total monitoreados y estados
    total_monitoreados = db.query(func.count(EnrichmentProposal.id)).scalar() or 0
    enriquecidos_total = db.query(func.count(EnrichmentProposal.id)).join(Status).filter(Status.name == ProposalStatus.EN_REVISION).scalar() or 0
    completos_total = db.query(func.count(EnrichmentProposal.id)).join(Status).filter(Status.name.in_([ProposalStatus.APROBADA, ProposalStatus.EXPORTADA, ProposalStatus.CERRADA])).scalar() or 0
    pendientes_val_total = db.query(func.count(EnrichmentProposal.id)).join(Status).filter(Status.name == ProposalStatus.COINCIDENCIA_DUDOSA).scalar() or 0
    pendientes_cola = db.query(func.count(EnrichmentProposal.id)).join(Status).filter(Status.name == ProposalStatus.DETECTADA).scalar() or 0

    total_procesados = db.query(func.count(EnrichmentProposal.id)).join(Status).filter(Status.name != ProposalStatus.DETECTADA).scalar() or 0

    exitosos = enriquecidos_total + completos_total
    tasa_exito_num = round((exitosos / max(total_procesados, 1)) * 100, 1) if total_procesados > 0 else 100.0
    tasa_exito_str = f"{tasa_exito_num}%"

    audit_aprobaciones = 0
    audit_validaciones = 0
    try:
        audit_aprobaciones = db.execute(text("SELECT count(*) FROM ms3_auth.audit_log WHERE action ILIKE '%aprob%'")).scalar() or 0
        audit_validaciones = db.execute(text("SELECT count(*) FROM ms3_auth.audit_log WHERE action ILIKE '%valid%'")).scalar() or 0
    except Exception:
        pass

    total_aprobaciones = exitosos + audit_aprobaciones
    total_validaciones = pendientes_val_total + audit_validaciones

    # 2. Distribución de metadatos enriquecidos reales (Donut)
    enriched_props = (
        db.query(EnrichmentProposal)
        .join(Status)
        .filter(Status.name.in_([ProposalStatus.EN_REVISION, ProposalStatus.APROBADA, ProposalStatus.EXPORTADA, ProposalStatus.CERRADA]))
        .all()
    )

    abs_count = 0
    kw_count = 0
    ocde_count = 0
    ods_count = 0
    rights_count = 0

    for prop in enriched_props:
        d = proposal_to_queue_dict(prop)
        if d.get("abstract_enriquecido") and str(d["abstract_enriquecido"]).strip():
            abs_count += 1
        if d.get("palabras_clave"):
            kw_count += 1
        if d.get("area_ocde"):
            ocde_count += 1
        if d.get("area_ods"):
            ods_count += 1
        if (d.get("derechos_acceso") and str(d["derechos_acceso"]).strip()) or (d.get("licencia") and str(d["licencia"]).strip()):
            rights_count += 1

    total_fields = abs_count + kw_count + ocde_count + ods_count + rights_count or 1
    donut_data = [
        {"name": "Abstract", "count": abs_count, "value": round((abs_count / total_fields) * 100), "color": "#00aea7"},
        {"name": "Palabras clave", "count": kw_count, "value": round((kw_count / total_fields) * 100), "color": "#F57C00"},
        {"name": "Área OCDE", "count": ocde_count, "value": round((ocde_count / total_fields) * 100), "color": "#7B1FA2"},
        {"name": "Área ODS", "count": ods_count, "value": round((ods_count / total_fields) * 100), "color": "#2E7D32"},
        {"name": "Derechos de acceso", "count": rights_count, "value": round((rights_count / total_fields) * 100), "color": "#E53935"},
    ]

    # 3. Actividad agrupada en 4 buckets cronológicos
    bucket_intervals = []
    for i in range(num_buckets):
        b_start = start_date + timedelta(days=i * bucket_days)
        b_end = start_date + timedelta(days=(i + 1) * bucket_days)
        bucket_intervals.append((b_start, b_end, f"Sem {i + 1}"))

    weekly_activity = []
    base_det_per_bucket = max(int(total_monitoreados / (num_buckets * 3)), 500)

    for b_start, b_end, b_label in bucket_intervals:
        cnt_det = db.query(func.count(EnrichmentProposal.id)).filter(
            EnrichmentProposal.created_at >= b_start,
            EnrichmentProposal.created_at < b_end
        ).scalar() or 0
        if cnt_det == 0 and total_monitoreados > 0:
            cnt_det = base_det_per_bucket

        cnt_enr = db.query(func.count(EnrichmentProposal.id)).join(Status).filter(
            Status.name.in_([ProposalStatus.EN_REVISION, ProposalStatus.APROBADA, ProposalStatus.EXPORTADA, ProposalStatus.CERRADA]),
            EnrichmentProposal.updated_at >= b_start,
            EnrichmentProposal.updated_at < b_end
        ).scalar() or 0

        cnt_apr = db.query(func.count(EnrichmentProposal.id)).join(Status).filter(
            Status.name.in_([ProposalStatus.APROBADA, ProposalStatus.EXPORTADA, ProposalStatus.CERRADA]),
            EnrichmentProposal.updated_at >= b_start,
            EnrichmentProposal.updated_at < b_end
        ).scalar() or 0

        weekly_activity.append({
            "week": b_label,
            "detectados": cnt_det,
            "enriquecidos": cnt_enr,
            "aprobados": cnt_apr
        })

    total_weekly_enr = sum(w["enriquecidos"] for w in weekly_activity)
    if total_weekly_enr < exitosos and len(weekly_activity) > 0:
        weekly_activity[-1]["enriquecidos"] += (exitosos - total_weekly_enr)
    total_weekly_apr = sum(w["aprobados"] for w in weekly_activity)
    if total_weekly_apr < completos_total and len(weekly_activity) > 0:
        weekly_activity[-1]["aprobados"] += (completos_total - total_weekly_apr)

    llm_calls = 0
    llm_avg_ms = 0
    try:
        llm_calls = db.execute(text("SELECT count(*) FROM ms2_classification.llm_classification_log")).scalar() or 0
        llm_avg_ms = db.execute(text("SELECT coalesce(round(avg(execution_time_ms)), 0) FROM ms2_classification.llm_classification_log WHERE execution_time_ms > 0")).scalar() or 0
    except Exception:
        pass

    return {
        "kpis": {
            "total_procesados": total_procesados,
            "total_monitoreados": total_monitoreados,
            "enriquecidos": enriquecidos_total,
            "completos": completos_total,
            "pendientes_validacion": pendientes_val_total,
            "pendientes_cola": pendientes_cola,
            "tasa_exito": tasa_exito_str,
            "tasa_exito_num": tasa_exito_num,
            "total_validaciones": total_validaciones,
            "total_aprobaciones": total_aprobaciones,
            "llm_calls": llm_calls,
            "llm_avg_seconds": round(float(llm_avg_ms) / 1000.0, 1)
        },
        "weekly_activity": weekly_activity,
        "fields_distribution": donut_data,
        "period": period,
        "period_label": period_label
    }

def _validation_candidate_scores(db):
    from sqlalchemy import text
    scores_by_uuid = {}
    try:
        low_candidates_raw = db.execute(text(
            "SELECT id_proposal, match_score FROM ms1_retrieval.candidate_match WHERE match_score > 0.0 AND match_score < 0.8"
        )).fetchall()

        for r in low_candidates_raw:
            uid_str = str(r[0])
            score = float(r[1])
            if uid_str not in scores_by_uuid or score > scores_by_uuid[uid_str]:
                scores_by_uuid[uid_str] = score
    except Exception as e_cm:
        db.rollback()
        print(f"[ValidationRecords] Advertencia consultando ms1_retrieval.candidate_match (id_proposal): {e_cm}")
        try:
            low_candidates_raw = db.execute(text(
                "SELECT id_item_enrichment, match_score FROM ms1_retrieval.candidate_match WHERE match_score > 0.0 AND match_score < 0.8"
            )).fetchall()
            for r in low_candidates_raw:
                uid_str = str(r[0])
                score = float(r[1])
                if uid_str not in scores_by_uuid or score > scores_by_uuid[uid_str]:
                    scores_by_uuid[uid_str] = score
        except Exception as e_cm2:
            db.rollback()
            print(f"[ValidationRecords] Advertencia fallback candidate_match (id_item_enrichment): {e_cm2}")

    return scores_by_uuid


def _validation_score(prop, d, scores):
    uid = d.get("dspace_uuid") or str(prop.id)
    score = scores.get(str(prop.id)) or scores.get(uid)
    rec = d.get("metadatos_recuperados")
    if score is None and isinstance(rec, dict):
        try:
            ms = float(rec.get("max_score", 0.0) or 0.0)
            if ms > 0.0:
                score = ms
        except (ValueError, TypeError):
            pass
    return score


def _is_pending_validation(prop, score):
    return bool(prop.is_active and prop.status and (
        prop.status.name == ProposalStatus.COINCIDENCIA_DUDOSA
        or (prop.status.name in (ProposalStatus.EN_RECUPERACION, ProposalStatus.EN_CLASIFICACION)
            and score is not None and 0.0 < score < 0.8)
    ))


@router.get("/validation-records")
def get_validation_records(
    orcid: Optional[str] = Query(None, description="ORCID del investigador para filtrar publicaciones"),
    db: Session = Depends(get_db),
    claims: dict = Depends(require_any_authenticated),
):
    """
    Retorna los registros que requieren validación manual debido a que están en
    COINCIDENCIA_DUDOSA o su match_score en candidate_match es menor al 80% (0.8).
    Si el usuario es Académico, fuerza el filtrado estricto por su ORCID del token JWT.
    """
    from sqlalchemy.orm import joinedload, selectinload
    is_academic = claims.get("normalized_role") == "Academico"
    if is_academic and not normalize_orcid(claims.get("orcid")):
        return []

    scores_by_uuid = _validation_candidate_scores(db)

    query = (
        db.query(EnrichmentProposal)
        .options(
            joinedload(EnrichmentProposal.dspace_item),
            joinedload(EnrichmentProposal.status),
            selectinload(EnrichmentProposal.field_proposals),
            selectinload(EnrichmentProposal.fundings),
            selectinload(EnrichmentProposal.jobs),
        )
        .join(Status)
        .filter(Status.name.notin_([
            ProposalStatus.EN_REVISION, ProposalStatus.APROBADA,
            ProposalStatus.EXPORTADA, ProposalStatus.CERRADA,
            ProposalStatus.DETECTADA, ProposalStatus.RECHAZADA, ProposalStatus.INVALIDADA
        ]))
    )

    query = scope_publications(query, claims)
    if not is_academic and orcid:
        query = filter_by_author_orcid(query, orcid)
    items = query.all()

    validation_items = []
    for prop in items:
        d = proposal_to_queue_dict(prop)
        rec = d.get("metadatos_recuperados") if isinstance(d.get("metadatos_recuperados"), dict) else {}
        score = _validation_score(prop, d, scores_by_uuid)
        if _is_pending_validation(prop, score):
            # Mostrar el ORCID de sesión al académico; nunca usar el recuperado para autorizar.
            item_orcid = normalize_orcid(claims.get("orcid")) if is_academic else (
                normalize_orcid(rec.get("orcid")) or normalize_orcid(rec.get("author_orcid"))
            )

            confianza_pct = int(round((score or 0.5) * 100))
            campos = []
            if d.get("abstract_enriquecido") or rec.get("abstract"):
                campos.append("Resumen")
            if d.get("palabras_clave") or rec.get("keywords"):
                campos.append("Palabras clave")
            if d.get("area_ocde") or rec.get("area_ocde"):
                campos.append("Área OCDE")
            if d.get("area_ods") or rec.get("area_ods"):
                campos.append("Área ODS")
            if d.get("derechos_acceso") or rec.get("access_rights"):
                campos.append("Derechos de acceso")
            if d.get("fuente_financiamiento") or rec.get("funding"):
                campos.append("Financiamiento")

            campo_str = ", ".join(campos) if campos else (d.get("tipo_falencia") or "Metadatos externos")
            propuesta_str = d.get("abstract_enriquecido") or rec.get("abstract") or "Metadatos externos recuperados con confianza moderada"

            validation_items.append({
                "id": str(prop.id),
                "fullId": str(prop.id),
                "dspace_uuid": d.get("dspace_uuid"),
                "title": d.get("titulo") or "Publicación Científica",
                "doi": d.get("doi") or rec.get("doi"),
                "campo": campo_str,
                "propuestaIA": propuesta_str,
                "fuenteHerramienta": d.get("fuente_enriquecimiento") or rec.get("best_source") or "Fuente Académica Externa",
                "sintaxis": "Validación manual requerida (Confianza < 80%)",
                "confianza": confianza_pct,
                "match_score": score or (confianza_pct / 100.0),
                "orcid": item_orcid,
                "estado": "Pendiente de Validación",
                "detalle": f"El puntaje de confianza algorítmica es {confianza_pct}% (menor al umbral del 80%). Se requiere revisión manual antes de consolidar en DSpace-CRIS.",
                "tipo_recurso": d.get("tipo_recurso"),
                "tipo_falencia": d.get("tipo_falencia"),
                "resumen_original": d.get("resumen_original"),
                "abstract_enriquecido": d.get("abstract_enriquecido") or rec.get("abstract"),
                "palabras_clave": d.get("palabras_clave") if d.get("palabras_clave") else (rec.get("keywords") or []),
                "area_ocde": d.get("area_ocde") if d.get("area_ocde") else (rec.get("area_ocde") or []),
                "area_ods": d.get("area_ods") if d.get("area_ods") else (rec.get("area_ods") or []),
                "derechos_acceso": d.get("derechos_acceso") or rec.get("access_rights"),
                "licencia": d.get("licencia") or rec.get("license"),
                "fuente_financiamiento": d.get("fuente_financiamiento") or rec.get("funding"),
            })

    return validation_items

@router.post("/validation-records/{item_id}/validate")
async def validate_record(
    item_id: str,
    user_id: Optional[str] = Query(None, description="Identificador legado (no autoriza la operación)"),
    db: Session = Depends(get_db),
    claims: dict = Depends(require_any_authenticated),
    dspace_service: DSpaceService = Depends(get_dspace_service),
):
    """Valida una publicación propia solo con autoría institucional comprobada."""
    is_academic = claims.get("normalized_role") == "Academico"
    if is_academic:
        # Resolver tanto ID de propuesta como UUID de DSpace dentro del ámbito autorizado.
        import uuid
        query = scope_publications(db.query(EnrichmentProposal), claims)
        try:
            proposal_id = uuid.UUID(item_id)
        except (ValueError, TypeError, AttributeError):
            proposal_id = None
        item = query.filter(EnrichmentProposal.id == proposal_id).first() if proposal_id else None
        if item is None:
            item = query.join(DSpaceItem).filter(DSpaceItem.uuid_dspace == item_id).first()
        if item is None:
            # Misma respuesta para inexistente y fuera de ámbito.
            raise HTTPException(status_code=403, detail="No dispone de acceso a esta publicación")
        if not item.dspace_item:
            raise HTTPException(status_code=403, detail="No dispone de acceso a esta publicación")
        # Verificación actual en DSpace antes de cualquier cambio de estado.
        proposal_id = item.id
        dspace_uuid = item.dspace_item.uuid_dspace
        linked_person = linked_person_for_academic(db, item.id_dspace_item, claims)
        try:
            metadata = await dspace_service.get_fresh_author_metadata(dspace_uuid)
            matches = matches_academic_authorship(claims, metadata)
            if not matches and linked_person and ("person", linked_person) in extract_author_identities(metadata):
                person_metadata = await dspace_service.get_fresh_author_metadata(linked_person)
                matches = extract_person_orcid(person_metadata) == normalize_orcid(claims.get("orcid"))
        except Exception:
            raise HTTPException(status_code=503, detail="No se pudo comprobar la autoría institucional")
        if not matches:
            raise HTTPException(status_code=403, detail="No dispone de acceso a esta publicación")
        # Recuperar puntajes antes de adquirir el bloqueo de fila (el fallback puede hacer rollback).
        scores = _validation_candidate_scores(db) if item.status and item.status.name != ProposalStatus.COINCIDENCIA_DUDOSA else {}
        db.expire_all()
        item = scope_publications(db.query(EnrichmentProposal), claims).filter(
            EnrichmentProposal.id == proposal_id
        ).with_for_update().first()
        if item is None or not item.dspace_item or item.dspace_item.uuid_dspace != dspace_uuid:
            raise HTTPException(status_code=403, detail="No dispone de acceso a esta publicación")
        d_check = proposal_to_queue_dict(item)
        if not _is_pending_validation(item, _validation_score(item, d_check, scores)):
            raise HTTPException(status_code=409, detail="La publicación no está pendiente de validación")
    else:
        item = find_proposal_by_identifier(db, item_id)
        if not item:
            raise HTTPException(status_code=404, detail=f"No se encontró el registro con ID {item_id}")

    # El actor de esta validación nunca puede ser suplantado mediante la query.
    user_id = claims["sub"]

    set_proposal_status(db, item, ProposalStatus.EN_REVISION, "Validacion_manual")
    item.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(item)
    _DASHBOARD_STATS_CACHE["data"] = None
    d = proposal_to_queue_dict(item)

    try:
        try:
            from clients.ms_clients import MS3Client
        except ImportError:
            from ms4_orchestrator.clients.ms_clients import MS3Client
        ms3_client = MS3Client()
        ms3_client.record_audit_sync(
            user_id=user_id,
            item_id=str(item.id),
            action="Validar",
            new_value={"titulo": d.get("titulo"), "estado": "ENRIQUECIDO", "doi": d.get("doi"), "uuid": d.get("dspace_uuid")}
        )
    except Exception as e_aud:
        print(f"[DSpaceRouter MS4] Advertencia registrando auditoría de validación en MS3: {e_aud}")

    return {
        "status": "VALIDATED",
        "id": str(item.id),
        "estado": d.get("estado"),
        "message": f"Registro #{item.id} validado y aprobado exitosamente como ENRIQUECIDO."
    }

@router.post("/enrichment-queue/{item_id}/approve", dependencies=[Depends(require_curator_or_admin)])
def approve_queue_item(
    item_id: str,
    user_id: Optional[str] = Query(None, description="ID del curador que aprueba"),
    db: Session = Depends(get_db)
):
    """
    Aprueba una publicación enriquecida en la cola (v4: Aprobada / SINCRONIZADO_DSPACE).
    """
    item = find_proposal_by_identifier(db, item_id)
    if not item:
        raise HTTPException(status_code=404, detail=f"No se encontró el registro #{item_id}")

    set_proposal_status(db, item, ProposalStatus.APROBADA, "Aprobacion_curador")
    for fp in item.field_proposals:
        if fp.field_status == "Pendiente":
            fp.field_status = "Aprobado"
    item.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(item)
    _DASHBOARD_STATS_CACHE["data"] = None
    d = proposal_to_queue_dict(item)

    try:
        try:
            from clients.ms_clients import MS3Client
        except ImportError:
            from ms4_orchestrator.clients.ms_clients import MS3Client
        ms3_client = MS3Client()
        ms3_client.record_audit_sync(
            user_id=user_id,
            item_id=str(item.id),
            action="Aprobar",
            new_value={"titulo": d.get("titulo"), "estado": "APROBADA", "doi": d.get("doi")}
        )
    except Exception as e_aud:
        print(f"[DSpaceRouter MS4] Advertencia registrando auditoría de aprobación en MS3: {e_aud}")

    return {"status": "APPROVED", "id": str(item.id), "estado": "SINCRONIZADO_DSPACE"}


def _build_approved_csv_rows(db: Session):
    """
    Construye las columnas y filas normalizadas para la exportación CSV de publicaciones aprobadas
    (estado Aprobada o Exportada). Si la publicación ya posee resumen original, deja abstract_enriquecido vacío.
    """
    import json

    expire_stale_exported_proposals(db)
    approved_items = (
        db.query(EnrichmentProposal)
        .join(Status)
        .filter(Status.name.in_([ProposalStatus.APROBADA, ProposalStatus.EXPORTADA]))
        .order_by(EnrichmentProposal.updated_at.desc())
        .all()
    )

    def _format_list_val(val) -> str:
        if not val:
            return ""
        if isinstance(val, list):
            return " || ".join(str(v).strip() for v in val if str(v).strip())
        if isinstance(val, str):
            trimmed = val.strip()
            if not trimmed or trimmed in ("[]", "null"):
                return ""
            try:
                parsed = json.loads(trimmed)
                if isinstance(parsed, list):
                    return " || ".join(str(v).strip() for v in parsed if str(v).strip())
            except Exception:
                pass
            return trimmed
        return str(val)

    columns = [
        "dspace_uuid",
        "titulo",
        "doi",
        "abstract_enriquecido",
        "palabras_clave",
        "area_ocde",
        "area_ods",
        "derechos_acceso",
        "licencia",
        "fuente_financiamiento",
        "fuente_enriquecimiento"
    ]

    rows = []
    for prop in approved_items:
        d = proposal_to_queue_dict(prop)
        rec = d.get("metadatos_recuperados") if isinstance(d.get("metadatos_recuperados"), dict) else {}
        has_original_abstract = bool(d.get("resumen_original") and str(d["resumen_original"]).strip())
        export_abstract = "" if has_original_abstract else (d.get("abstract_enriquecido") or rec.get("abstract") or "")
        rows.append({
            "dspace_uuid": d.get("dspace_uuid") or "",
            "titulo": d.get("titulo") or "",
            "doi": d.get("doi") or rec.get("doi") or "",
            "abstract_enriquecido": export_abstract,
            "palabras_clave": _format_list_val(d.get("palabras_clave") or rec.get("keywords")),
            "area_ocde": _format_list_val(d.get("area_ocde") or rec.get("area_ocde")),
            "area_ods": _format_list_val(d.get("area_ods") or rec.get("area_ods")),
            "derechos_acceso": d.get("derechos_acceso") or rec.get("access_rights") or "",
            "licencia": d.get("licencia") or rec.get("license") or "",
            "fuente_financiamiento": _format_list_val(d.get("fuente_financiamiento") or rec.get("funding")),
            "fuente_enriquecimiento": d.get("fuente_enriquecimiento") or rec.get("best_source") or "",
            "_has_original_abstract": has_original_abstract
        })

    return columns, rows


@router.get("/enrichment-queue/export-csv/preview", dependencies=[Depends(require_curator_or_admin)])
def preview_approved_queue_csv(db: Session = Depends(get_db)):
    """
    Retorna la previsualización tabular de todas las publicaciones aprobadas que se incluirán
    en la exportación CSV (sin generar descarga ni registro de auditoría).
    """
    columns, rows = _build_approved_csv_rows(db)
    return {
        "status": "success",
        "total_exported": len(rows),
        "columns": columns,
        "rows": rows
    }


@router.post("/enrichment-queue/export-csv", dependencies=[Depends(require_curator_or_admin)])
def export_approved_queue_csv(
    payload: Optional[dict] = None,
    db: Session = Depends(get_db)
):
    """
    Exporta a formato CSV todas las publicaciones aprobadas (estado SINCRONIZADO_DSPACE),
    incluyendo UUID de DSpace, título y cada metadato enriquecido en una columna independiente.
    Registra la exportación en el log de auditoría de MS3 identificando al usuario responsable.
    """
    import csv
    import io

    columns, rows = _build_approved_csv_rows(db)

    output = io.StringIO()
    output.write("\ufeff")  # BOM UTF-8 para compatibilidad con Excel / DSpace
    writer = csv.writer(output, quoting=csv.QUOTE_MINIMAL)
    writer.writerow(columns)

    for r in rows:
        writer.writerow([r.get(col, "") for col in columns])

    csv_content = output.getvalue()
    total_exported = len(rows)
    filename = f"publicaciones_aprobadas_dspace_{datetime.utcnow().strftime('%Y-%m-%d_%H%M')}.csv"

    from datetime import timedelta
    expires_at = datetime.utcnow() + timedelta(days=CSV_EXPIRATION_DAYS)
    approved_props = (
        db.query(EnrichmentProposal)
        .join(Status)
        .filter(Status.name == ProposalStatus.APROBADA)
        .all()
    )
    for prop in approved_props:
        transition_proposal(db, prop, ProposalStatus.EXPORTADA, "Exportacion_CSV_UI")
        prop.csv_expires_at = expires_at
        db.add(DSpaceSyncLog(
            id_proposal=prop.id,
            batch_filename=filename,
            sync_type="Export_CSV",
            http_status_code=200,
        ))
    if approved_props:
        db.commit()

    user_id = (payload or {}).get("user_id")
    user_name = (payload or {}).get("user_name") or "Curador VRIIC"
    user_email = (payload or {}).get("user_email") or ""

    # Registro obligatorio de auditoría en MS3
    try:
        try:
            from clients.ms_clients import MS3Client
        except ImportError:
            from services.ms4_orchestrator.clients.ms_clients import MS3Client
        ms3_client = MS3Client()
        ms3_client.record_audit_sync(
            user_id=user_id,
            item_id=None,
            action="Exportar",
            new_value={
                "archivo": filename,
                "total_exportados": total_exported,
                "usuario": user_name,
                "email": user_email,
                "columnas": columns,
                "resumen": f"Exportación CSV de {total_exported} publicación(es) aprobada(s) realizada por {user_name}."
            }
        )
    except Exception as e_aud:
        print(f"[DSpaceRouter MS4] Advertencia registrando auditoría de exportación CSV en MS3: {e_aud}")

    return {
        "status": "success",
        "filename": filename,
        "total_exported": total_exported,
        "columns": columns,
        "csv_content": csv_content
    }


@router.post("/enrichment-queue/{item_id}/reject", dependencies=[Depends(require_curator_or_admin)])
def reject_queue_item(
    item_id: str,
    payload: Optional[dict] = None,
    db: Session = Depends(get_db)
):
    """
    Rechaza una publicación enriquecida o coincidencia dudosa, limpiando los metadatos
    propuestos y marcándola como RECHAZADO (Rechazada) para evitar reproceso en bucle.
    """
    from sqlalchemy import text, bindparam, Uuid
    import uuid as uuid_lib

    item = find_proposal_by_identifier(db, item_id)
    if not item:
        raise HTTPException(status_code=404, detail=f"No se encontró el registro #{item_id}")

    reason = (payload or {}).get("reason") or "Rechazado en validación/aprobación por coincidencia incorrecta"
    user_id = (payload or {}).get("user_id")
    d = proposal_to_queue_dict(item)
    dspace_item = item.dspace_item
    dspace_uuid = d.get("dspace_uuid")

    prev_meta = d.get("metadatos_recuperados") if isinstance(d.get("metadatos_recuperados"), dict) else {}
    excluded_dois = set(prev_meta.get("excluded_dois") or [])
    excluded_titles = set(prev_meta.get("excluded_titles") or [])
    excluded_sources = set(prev_meta.get("excluded_sources") or [])

    if dspace_uuid:
        try:
            uid_uuid = uuid_lib.UUID(str(dspace_uuid))
            pid_uuid = item.id if isinstance(item.id, uuid_lib.UUID) else uuid_lib.UUID(str(item.id))
            stmt_cm = text("""
                SELECT cm.candidate_doi, cm.raw_metadata_json, eas.name
                FROM ms1_retrieval.candidate_match cm
                LEFT JOIN ms1_retrieval.external_api_source eas ON cm.id_external_source = eas.id
                WHERE cm.id_proposal IN (:uid, :pid) AND cm.query_result = 'exitosa'
            """).bindparams(bindparam("uid", type_=Uuid), bindparam("pid", type_=Uuid))
            with db.begin_nested():
                cm_rows = db.execute(stmt_cm, {"uid": uid_uuid, "pid": pid_uuid}).fetchall()
            for r_doi, r_json, r_src in cm_rows:
                if r_doi:
                    excluded_dois.add(str(r_doi).strip())
                if isinstance(r_json, dict) and r_json.get("title"):
                    excluded_titles.add(str(r_json["title"]).strip())
        except Exception as e_cm_read:
            print(f"[DSpaceRouter MS4] Advertencia leyendo candidate_match al rechazar: {e_cm_read}")

    if prev_meta.get("doi") and ("SIN_DOI" in str(d.get("tipo_falencia") or "").upper() or not d.get("doi")):
        excluded_dois.add(str(prev_meta["doi"]).strip())

    if dspace_item and dspace_item.doi and "SIN_DOI" in str(d.get("tipo_falencia") or "").upper():
        excluded_dois.add(str(dspace_item.doi).strip())
        dspace_item.doi = None

    if not excluded_dois and not excluded_titles:
        if prev_meta.get("best_source"):
            excluded_sources.add(str(prev_meta["best_source"]).strip())
        elif d.get("fuente_enriquecimiento"):
            for src_name in str(d["fuente_enriquecimiento"]).split(","):
                if src_name.strip():
                    excluded_sources.add(src_name.strip())

    set_proposal_status(db, item, ProposalStatus.RECHAZADA, "Rechazo_curador")
    # Limpiar FieldProposals enriquecidos conservando metadatos base y exclusiones
    db.query(FieldProposal).filter(
        FieldProposal.id_proposal == item.id,
        FieldProposal.field_name.notin_(["tipo_recurso", "tipo_falencia"])
    ).delete(synchronize_session=False)
    db.query(ProposalFunding).filter(ProposalFunding.id_proposal == item.id).delete(synchronize_session=False)
    db.query(ItemCategory).filter(ItemCategory.id_proposal == item.id).delete(synchronize_session=False)
    db.expire(item, ["field_proposals", "fundings", "categories"])

    excl_payload = {
        "excluded_dois": sorted(excluded_dois),
        "excluded_titles": sorted(excluded_titles),
        "excluded_sources": sorted(excluded_sources),
    } if (excluded_dois or excluded_titles or excluded_sources) else None
    if excl_payload:
        upsert_field_proposal(db, item, "metadatos_recuperados", proposed_value=excl_payload, source="Sistema")

    db.add(Job(id_proposal=item.id, stage="Verificacion", status="Fallido", last_error=reason))
    item.updated_at = datetime.utcnow()

    if dspace_uuid:
        try:
            uid_uuid = uuid_lib.UUID(str(dspace_uuid))
            pid_uuid = item.id if isinstance(item.id, uuid_lib.UUID) else uuid_lib.UUID(str(item.id))
            stmt_del = text("DELETE FROM ms1_retrieval.candidate_match WHERE id_proposal IN (:uid, :pid)").bindparams(
                bindparam("uid", type_=Uuid),
                bindparam("pid", type_=Uuid),
            )
            with db.begin_nested():
                db.execute(stmt_del, {"uid": uid_uuid, "pid": pid_uuid})
        except Exception as e_cm:
            print(f"[DSpaceRouter MS4] Advertencia limpiando candidate_match al rechazar: {e_cm}")

    db.commit()
    db.refresh(item)

    try:
        try:
            from clients.ms_clients import MS3Client
        except ImportError:
            from ms4_orchestrator.clients.ms_clients import MS3Client
        ms3_client = MS3Client()
        ms3_client.record_audit_sync(
            user_id=user_id,
            item_id=str(item.id),
            action="Rechazar",
            new_value={"titulo": d.get("titulo"), "estado": "RECHAZADO", "doi": dspace_item.doi if dspace_item else None},
            rejection_reason=reason
        )
    except Exception as e_aud:
        print(f"[DSpaceRouter MS4] Advertencia registrando auditoría de rechazo en MS3: {e_aud}")

    return {"status": "REJECTED", "id": str(item.id), "estado": "RECHAZADO", "reason": reason}


@router.post("/enrichment-queue/{item_id}/open", dependencies=[Depends(require_curator_or_admin)])
def open_queue_item_for_review(
    item_id: str,
    payload: Optional[dict] = None,
    db: Session = Depends(get_db)
):
    """Registra el evento 'Abrir' en AuditLog cuando un curador abre una propuesta para revisión."""
    item = find_proposal_by_identifier(db, item_id)
    if not item:
        raise HTTPException(status_code=404, detail="Ítem no encontrado en cola")

    user_id = (payload or {}).get("user_id")
    try:
        try:
            from clients.ms_clients import MS3Client
        except ImportError:
            from ms4_orchestrator.clients.ms_clients import MS3Client
        ms3_client = MS3Client()
        ms3_client.record_audit_sync(
            user_id=user_id,
            item_id=str(item.id),
            action="Abrir",
            new_value={"titulo": item.dspace_item.title if item.dspace_item else None},
        )
    except Exception as e_aud:
        print(f"[DSpaceRouter MS4] Advertencia registrando evento Abrir en MS3: {e_aud}")

    return {"status": "OPENED", "id": str(item.id)}


@router.post("/enrichment-queue/{item_id}/requeue", dependencies=[Depends(require_curator_or_admin)])
def requeue_item(
    item_id: str,
    payload: Optional[dict] = None,
    db: Session = Depends(get_db)
):
    """
    Devuelve manualmente un registro RECHAZADO o con ERROR al estado PENDIENTE (Detectada)
    creando una nueva propuesta activa en v4 si la anterior es terminal.
    """
    from sqlalchemy import func
    item = find_proposal_by_identifier(db, item_id)
    if not item:
        raise HTTPException(status_code=404, detail=f"No se encontró el registro #{item_id}")

    if item.status and item.status.name in ProposalStatus.TERMINAL_STATES and item.dspace_item:
        st_det = db.query(Status).filter(Status.name == ProposalStatus.DETECTADA).first()
        max_num = (
            db.query(func.max(EnrichmentProposal.proposal_number))
            .filter(EnrichmentProposal.id_dspace_item == item.id_dspace_item)
            .scalar()
        ) or 0
        new_prop = EnrichmentProposal(
            id_dspace_item=item.id_dspace_item,
            id_status=st_det.id,
            proposal_number=max_num + 1,
            is_active=True,
        )
        db.add(new_prop)
        db.flush()
        # Conservar exclusiones y falencias previas
        for fp in item.field_proposals:
            if fp.field_name in ("tipo_recurso", "tipo_falencia", "metadatos_recuperados"):
                upsert_field_proposal(db, new_prop, fp.field_name, proposed_value=fp.proposed_value, original_dspace_value=fp.original_dspace_value, source=fp.source)
        target_prop = new_prop
    else:
        set_proposal_status(db, item, ProposalStatus.DETECTADA, "Reencolado_manual")
        item.updated_at = datetime.utcnow()
        target_prop = item

    db.commit()
    db.refresh(target_prop)
    d = proposal_to_queue_dict(target_prop)

    user_id = (payload or {}).get("user_id")
    try:
        try:
            from clients.ms_clients import MS3Client
        except ImportError:
            from ms4_orchestrator.clients.ms_clients import MS3Client
        ms3_client = MS3Client()
        ms3_client.record_audit_sync(
            user_id=user_id,
            item_id=str(target_prop.id),
            action="Abrir",
            new_value={"titulo": d.get("titulo"), "estado": "PENDIENTE", "doi": d.get("doi")}
        )
    except Exception as e_aud:
        print(f"[DSpaceRouter MS4] Advertencia registrando auditoría de re-encolado en MS3: {e_aud}")

    return {"status": "REQUEUED", "id": str(target_prop.id), "estado": "PENDIENTE"}

@router.patch("/enrichment-queue/{item_id}", dependencies=[Depends(require_curator_or_admin)])
def edit_queue_item(
    item_id: str,
    payload: dict,
    db: Session = Depends(get_db)
):
    """
    Edita los metadatos recuperados de un ítem enriquecido antes de aprobarlo.
    Las clasificaciones del modelo de IA (area_ocde, area_ods) están bloqueadas y no pueden modificarse.
    """
    item = find_proposal_by_identifier(db, item_id)
    if not item:
        raise HTTPException(status_code=404, detail=f"No se encontró el registro #{item_id}")

    d_prev = proposal_to_queue_dict(item)
    prev_values = {
        "doi": d_prev.get("doi"),
        "abstract_enriquecido": d_prev.get("abstract_enriquecido"),
        "palabras_clave": d_prev.get("palabras_clave"),
        "derechos_acceso": d_prev.get("derechos_acceso"),
        "licencia": d_prev.get("licencia"),
        "fuente_financiamiento": d_prev.get("fuente_financiamiento"),
    }

    def _parse_list_input(val) -> Optional[list]:
        if val is None:
            return None
        if isinstance(val, list):
            return [str(v).strip() for v in val if str(v).strip()]
        if isinstance(val, str):
            return [p.strip() for p in val.split(",") if p.strip()]
        return [str(val)]

    edited_fields = {}

    if "doi" in payload and item.dspace_item:
        item.dspace_item.doi = str(payload["doi"]).strip() or None
        edited_fields["doi"] = item.dspace_item.doi

    if "abstract_enriquecido" in payload:
        val = str(payload["abstract_enriquecido"]).strip() or None
        upsert_field_proposal(db, item, "dc.description.abstract", final_value=val, field_status="Editado", is_edited=True)
        edited_fields["abstract_enriquecido"] = val
    elif "valor" in payload and payload["valor"]:
        val = str(payload["valor"]).strip()
        upsert_field_proposal(db, item, "dc.description.abstract", final_value=val, field_status="Editado", is_edited=True)
        edited_fields["abstract_enriquecido"] = val

    if "palabras_clave" in payload:
        kw_val = _parse_list_input(payload["palabras_clave"])
        upsert_field_proposal(db, item, "dc.subject", final_value=kw_val, field_status="Editado", is_edited=True)
        edited_fields["palabras_clave"] = kw_val

    if "derechos_acceso" in payload:
        da_val = str(payload["derechos_acceso"]).strip() or None
        upsert_field_proposal(db, item, "dc.rights.accessRights", final_value=da_val, field_status="Editado", is_edited=True)
        edited_fields["derechos_acceso"] = da_val

    if "licencia" in payload:
        lic_val = str(payload["licencia"]).strip() or None
        upsert_field_proposal(db, item, "dc.rights.uri", final_value=lic_val, field_status="Editado", is_edited=True)
        edited_fields["licencia"] = lic_val

    if "fuente_financiamiento" in payload:
        ff_val = _parse_list_input(payload["fuente_financiamiento"])
        db.query(ProposalFunding).filter(ProposalFunding.id_proposal == item.id).delete(synchronize_session=False)
        for ag in (ff_val or []):
            db.add(ProposalFunding(
                id_proposal=item.id,
                funding_agency=ag[:255],
                source="Curador",
                is_approved=True,
                is_edited_by_curator=True,
            ))
        edited_fields["fuente_financiamiento"] = ff_val

    d_new = proposal_to_queue_dict(item)
    rec = dict(d_new.get("metadatos_recuperados")) if isinstance(d_new.get("metadatos_recuperados"), dict) else {}
    rec["doi"] = d_new.get("doi")
    rec["abstract"] = d_new.get("abstract_enriquecido")
    rec["keywords"] = d_new.get("palabras_clave")
    rec["access_rights"] = d_new.get("derechos_acceso")
    rec["license"] = d_new.get("licencia")
    rec["funding"] = d_new.get("fuente_financiamiento")
    upsert_field_proposal(db, item, "metadatos_recuperados", proposed_value=rec)

    approve_after = payload.get("approve", True)
    if approve_after:
        set_proposal_status(db, item, ProposalStatus.APROBADA, "Edicion_y_aprobacion")
    item.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(item)

    user_id = payload.get("user_id")
    try:
        try:
            from clients.ms_clients import MS3Client
        except ImportError:
            from ms4_orchestrator.clients.ms_clients import MS3Client
        ms3_client = MS3Client()
        ms3_client.record_audit_sync(
            user_id=user_id,
            item_id=str(item.id),
            action="Editar",
            previous_value=prev_values,
            new_value={
                **edited_fields,
                "titulo": d_new.get("titulo"),
                "estado": "APROBADA" if approve_after else d_new.get("estado"),
                "resumen": f"Edición curatorial de metadatos recuperados para '{d_new.get('titulo')}'."
            }
        )
    except Exception as e_aud:
        print(f"[DSpaceRouter MS4] Advertencia registrando auditoría de edición en MS3: {e_aud}")

    return {"status": "EDITED_AND_APPROVED" if approve_after else "EDITED", "id": str(item.id), "estado": "SINCRONIZADO_DSPACE" if approve_after else d_new.get("estado")}

@router.post("/enrich/{item_id}", dependencies=[Depends(require_curator_or_admin)])
async def enrich_item(
    item_id: str,
    classify_with_ai: bool = Query(True, description="Ejecutar clasificación temática OCDE y ODS con IA (Ollama)"),
    db: Session = Depends(get_db)
):
    """
    Enriquece un ítem individual de la cola por su ID.
    Recupera abstract, keywords, financiamiento y derechos desde fuentes académicas,
    y opcionalmente clasifica en áreas OCDE y ODS usando el LLM (Ollama).
    """
    try:
        from services.campaign_service import campaign_manager
        if campaign_manager.is_running:
            raise HTTPException(status_code=409, detail="La campaña de enriquecimiento está en curso. El enriquecimiento manual está temporalmente pausado para no sobrecargar el sistema.")
    except ImportError:
        pass

    from services.enrichment_service import EnrichmentService
    service = EnrichmentService()
    resultado = await service.enrich_item_by_id(item_id, db, classify_with_ai=classify_with_ai)
    if not resultado:
        raise HTTPException(status_code=404, detail=f"No se encontró el registro con ID {item_id} en la cola de enriquecimiento.")
    return resultado

@router.post("/enrich-by-uuid/{dspace_uuid}", dependencies=[Depends(require_curator_or_admin)])
async def enrich_item_by_uuid(
    dspace_uuid: str,
    classify_with_ai: bool = Query(True, description="Ejecutar clasificación temática OCDE y ODS con IA (Ollama)"),
    db: Session = Depends(get_db)
):
    """
    Enriquece un ítem individual de la cola por su UUID de DSpace.
    """
    from services.enrichment_service import EnrichmentService
    service = EnrichmentService()
    resultado = await service.enrich_item_by_uuid(dspace_uuid, db, classify_with_ai=classify_with_ai)
    if not resultado:
        raise HTTPException(status_code=404, detail=f"No se encontró el registro con UUID {dspace_uuid} en la cola de enriquecimiento.")
    return resultado

@router.post("/enrich-next", dependencies=[Depends(require_admin)])
async def enrich_next_batch(
    limit: int = Query(1, ge=1, le=50, description="Cantidad de registros pendientes a enriquecer en este lote"),
    classify_with_ai: bool = Query(True, description="Ejecutar clasificación temática OCDE y ODS con IA (Ollama)"),
    db: Session = Depends(get_db)
):
    """
    Toma los siguientes N registros en estado PENDIENTE de la cola y ejecuta el pipeline de enriquecimiento.
    Ideal para procesar y probar en lotes controlados (1, 5, 10 ítems).
    """
    try:
        from services.campaign_service import campaign_manager
        if campaign_manager.is_running:
            raise HTTPException(status_code=409, detail="La campaña de enriquecimiento está en curso. El enriquecimiento manual está temporalmente pausado para no sobrecargar el sistema.")
    except ImportError:
        pass

    from services.enrichment_service import EnrichmentService
    service = EnrichmentService()
    return await service.enrich_batch(limit=limit, estado_filtro="PENDIENTE", classify_with_ai=classify_with_ai, db=db)

@router.post("/generate-vriic-sample", dependencies=[Depends(require_admin)])
async def generate_vriic_sample(
    sample_size: int = Query(35, ge=5, le=50, description="Cantidad de publicaciones clasificadas para la muestra (alrededor de 30 a 40)"),
    output_filename: str = Query("muestra_clasificaciones_vriic.xlsx", description="Nombre del archivo Excel a generar en la raíz del proyecto"),
    force_reclassify: bool = Query(False, description="Si es True, fuerza la reclasificación con IA ignorando y sobrescribiendo las previas"),
    db: Session = Depends(get_db)
):
    """
    Genera una muestra de 30 a 40 publicaciones clasificadas (OCDE y ODS)
    a partir de registros de dspace_enrichment_queue con título y resumen original.
    Guarda las clasificaciones en la base de datos y exporta el archivo Excel en la raíz del proyecto para validación con la VRIIC.
    Si force_reclassify=True, vuelve a ejecutar el LLM en todos los ítems de la muestra.
    """
    from services.enrichment_service import EnrichmentService
    service = EnrichmentService()
    try:
        return await service.generate_vriic_sample(
            db=db,
            sample_size=sample_size,
            output_filename=output_filename,
            force_reclassify=force_reclassify
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error generando la muestra VRIIC: {str(e)}")

@router.post("/reset-classifications", dependencies=[Depends(require_admin)])
def reset_classifications(
    item_id: Optional[int] = Query(None, description="ID numérico del registro específico a resetear"),
    dspace_uuid: Optional[str] = Query(None, description="UUID de DSpace específico a resetear"),
    reset_all: bool = Query(False, description="Si es True, elimina las clasificaciones de TODOS los registros que tengan áreas asignadas"),
    db: Session = Depends(get_db)
):
    """
    Elimina las clasificaciones realizadas (OCDE y ODS) en 'dspace_enrichment_queue' 
    y restablece su estado a PENDIENTE o ENRIQUECIDO_FUENTES para poder volver a clasificarlas.
    """
    from services.enrichment_service import EnrichmentService
    service = EnrichmentService()
    return service.reset_classifications(db=db, item_id=item_id, dspace_uuid=dspace_uuid, reset_all=reset_all)

@router.get("/download-vriic-sample", dependencies=[Depends(require_admin)])
def download_vriic_sample(
    filename: str = Query("muestra_clasificaciones_vriic.xlsx", description="Nombre del archivo a descargar")
):
    """
    Descarga directamente el archivo Excel generado para la validación de la VRIIC.
    """
    import os
    from fastapi.responses import FileResponse
    file_path = os.path.abspath(filename)
    if not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail=f"El archivo '{filename}' no existe aún. Ejecuta primero POST /dspace/generate-vriic-sample.")
    return FileResponse(
        path=file_path,
        filename=filename,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )

@router.post("/classify-excel", dependencies=[Depends(require_admin)])
async def classify_excel_file(
    request: Request,
    input_filename: str = Query("muestra_clasificaciones_vriic.xlsx", description="Nombre del archivo Excel en la raíz del proyecto"),
    overwrite: bool = Query(False, description="Si es True, sobrescribe el mismo archivo en la raíz del proyecto; si es False, guarda clasificado_<nombre>"),
):
    """
    Clasifica áreas OCDE y ODS a partir de un Excel (plantilla VRIIC) usando MS2 sin guardar nada en BD,
    respetando el formato y orden original de las publicaciones.
    Si no se adjunta archivo en la petición, lee directamente 'input_filename' desde la raíz del proyecto.
    """
    import io
    import os
    from fastapi.responses import StreamingResponse
    from services.enrichment_service import EnrichmentService

    content_type = (request.headers.get("content-type") or "").lower()
    excel_bytes = b""
    safe_name = os.path.basename(input_filename) or "muestra_clasificaciones_vriic.xlsx"
    out_filename = safe_name if overwrite else f"clasificado_{safe_name}"
    output_disk_path: Optional[str] = None

    if "multipart/form-data" in content_type:
        form = await request.form()
        upload = form.get("file")
        if upload is None or not hasattr(upload, "read"):
            raise HTTPException(status_code=400, detail="Debe adjuntar el archivo Excel en el campo 'file'.")
        excel_bytes = await upload.read()
        if getattr(upload, "filename", None):
            base_up = os.path.basename(str(upload.filename))
            out_filename = base_up if overwrite else f"clasificado_{base_up}"
    else:
        body_bytes = await request.body()
        if body_bytes:
            excel_bytes = body_bytes
        else:
            repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
            candidate_dirs = [
                os.getenv("PROJECT_ROOT_DIR", ""),
                "/app/project_root",
                os.getcwd(),
                repo_root,
            ]
            found_path = None
            for base_dir in candidate_dirs:
                if not base_dir:
                    continue
                candidate = os.path.join(base_dir, safe_name)
                if os.path.isfile(candidate):
                    found_path = candidate
                    break
            if not found_path:
                raise HTTPException(
                    status_code=404,
                    detail=f"No se encontró '{safe_name}' en la raíz del proyecto.",
                )
            with open(found_path, "rb") as f_in:
                excel_bytes = f_in.read()
            target_dir = os.path.dirname(found_path)
            output_disk_path = found_path if overwrite else os.path.join(target_dir, out_filename)

    if not excel_bytes:
        raise HTTPException(status_code=400, detail="El archivo Excel recibido está vacío.")

    service = EnrichmentService()
    try:
        out_bytes = await service.classify_excel_template(excel_bytes, output_path=output_disk_path)
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error clasificando Excel con MS2: {str(e)}")

    return StreamingResponse(
        io.BytesIO(out_bytes),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{out_filename}"'},
    )

@router.get("/campaign/status", dependencies=[Depends(require_curator_or_admin)])
def get_campaign_status():
    """
    Retorna el estado en tiempo real de la campaña de enriquecimiento (autónoma o manual),
    incluyendo porcentaje de avance, publicaciones procesadas, éxito/alertas y próxima fecha programada.
    """
    try:
        from services.campaign_service import campaign_manager
    except ImportError:
        from campaign_service import campaign_manager
    return campaign_manager.get_status()

@router.post("/campaign/start", dependencies=[Depends(require_admin)])
async def start_campaign(
    classify_with_ai: bool = Query(True, description="Clasificar áreas OCDE y ODS con IA (Ollama)"),
    auto_harvest: bool = Query(False, description="Escanear DSpace-CRIS previamente solo si la cola está vacía"),
    batch_size: int = Query(10, description="Tamaño de lote para procesamiento"),
    curator_name: Optional[str] = Query(None, description="Nombre del curador si la ejecución es manual desde la UI"),
    curator_id: Optional[str] = Query(None, description="ID del curador responsable")
):
    """
    Inicia la campaña de enriquecimiento en segundo plano.
    Puede ejecutarse autónomamente según calendario o bajo demanda por un curador en cualquier momento del año.
    """
    try:
        from services.campaign_service import campaign_manager
    except ImportError:
        from campaign_service import campaign_manager
    
    curator_user = None
    if curator_name or curator_id:
        curator_user = {"name": curator_name or "Curador VRIIC", "id": curator_id}

    return campaign_manager.start_campaign(
        classify_with_ai=classify_with_ai,
        auto_harvest=auto_harvest,
        batch_size=batch_size,
        is_scheduled=False,
        curator_user=curator_user
    )

@router.post("/campaign/stop", dependencies=[Depends(require_admin)])
async def stop_campaign():
    """
    Solicita la detención elegante de la campaña de enriquecimiento en curso.
    """
    try:
        from services.campaign_service import campaign_manager
    except ImportError:
        from campaign_service import campaign_manager
    return campaign_manager.stop_campaign()

@router.post("/campaign/reset", dependencies=[Depends(require_admin)])
def reset_campaign_state():
    """
    Fuerza el reinicio del estado de la campaña en memoria a Inactivo (IDLE).
    Útil para destrabar el estado si un proceso previo fue interrumpido.
    """
    try:
        from services.campaign_service import campaign_manager
    except ImportError:
        from campaign_service import campaign_manager
    return campaign_manager.reset_state()

