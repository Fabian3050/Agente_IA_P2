from fastapi import APIRouter, Depends, Query, HTTPException, Request
from sqlalchemy.orm import Session
from typing import Optional
from datetime import datetime

from services.dspace_service import DSpaceService, live_export_checker, live_curation_snapshot
from services.orchestrator_service import MS4Orchestrator
from services.publication_access import scope_publications, filter_by_author_orcid, linked_person_for_academic
from services.publication_identity import (
    normalize_orcid, matches_academic_authorship, extract_author_identities, extract_person_orcid,
)
from common.database import get_db
from services.audit_outbox import enqueue_audit
from common.input_security import workbook_path, validate_workbook
from common.rbac import require_admin, require_curator_or_admin, require_any_authenticated
from models import (
    DSpaceItem, EnrichmentProposal, Status, ProposalStatus,
    FieldProposal, ProposalFunding, ItemCategory, CategoryCatalog, Job, DSpaceSyncLog, ProposalStatusHistory
)
from services.proposal_adapter import (
    V4_TO_UI_ESTADO, UI_TO_V4_ESTADOS, set_proposal_status, set_proposal_ui_estado,
    upsert_field_proposal, find_proposal_by_identifier, proposal_to_queue_dict,
    load_metrics_history, transition_proposal, expire_stale_exported_proposals, CSV_EXPIRATION_DAYS,
    lock_proposal, require_state, InvalidStateTransitionError, completeness_fields, TARGET_FIELDS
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
    page: int = Query(0, ge=0, le=100000, description="Número de página (índice base 0)"),
    size: int = Query(20, ge=1, le=100, description="Cantidad de registros de metadatos por página"),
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
        return await dspace_service.count_missing_metadata_optimized(save_to_db=save_to_db, db=db, use_cache=use_cache, actor_id=claims["sub"])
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
    if "completeness_fields" in d:
        fields = d["completeness_fields"]
        before = set(fields["original"])
        phase = "verified" if d.get("estado_v4") == ProposalStatus.CERRADA else "approved" if d.get("estado_v4") in (ProposalStatus.APROBADA, ProposalStatus.EXPORTADA) else "proposed"
        return round(100 * len(before | set(fields[phase])) / 6), round(100 * len(before) / 6)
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
    if "original_fields" in d:
        from services.proposal_adapter import _normalize_field_value
        keys = ("dc.description.sponsorship", "dc.description.abstract", "dc.subject", "area_ocde", "area_ods", "dc.rights.accessRights")
        count_pre = sum(bool(_normalize_field_value(d["original_fields"].get(key))) for key in keys)
        proposed_flags = dict(zip(keys, [has_funding, has_abstract, has_keywords, has_ocde, has_ods, has_access]))
        count_post = sum(bool(_normalize_field_value(d["original_fields"].get(key))) or proposed_flags[key] for key in keys)
        completitud = round(count_post / 6 * 100)
    else:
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
    from sqlalchemy.orm import selectinload, joinedload
    query = db.query(EnrichmentProposal).join(DSpaceItem).join(Status).options(
        joinedload(EnrichmentProposal.dspace_item), joinedload(EnrichmentProposal.status),
        selectinload(EnrichmentProposal.field_proposals), selectinload(EnrichmentProposal.fundings),
        selectinload(EnrichmentProposal.categories), selectinload(EnrichmentProposal.jobs),
        selectinload(EnrichmentProposal.sync_logs))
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
    items = query.order_by(EnrichmentProposal.created_at.asc(), EnrichmentProposal.id.asc()).offset(page * size).limit(size).all()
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
        ranked = db.query(EnrichmentProposal.id.label("id"), func.row_number().over(
            partition_by=EnrichmentProposal.id_dspace_item,
            order_by=EnrichmentProposal.proposal_number.desc()).label("rn")).subquery()
        from sqlalchemy.orm import joinedload, selectinload
        latest = db.query(EnrichmentProposal).join(ranked, ranked.c.id == EnrichmentProposal.id).filter(ranked.c.rn == 1).options(
            joinedload(EnrichmentProposal.status), selectinload(EnrichmentProposal.field_proposals),
            selectinload(EnrichmentProposal.fundings), selectinload(EnrichmentProposal.categories)).all()
        snapshot = next(iter(load_metrics_history(1)), {})
        total_monitoreados = snapshot.get("total_valid_resource_types") or len(latest)
        metadatos_enriquecidos = pendientes_validacion = registros_incompletos = verified_total = 0
        original_count = proposed_count = approved_count = verified_count = 0
        missing = {name: 0 for name in TARGET_FIELDS}
        for prop in latest:
            f = completeness_fields(prop)
            original, proposed, approved, verified = map(set, (f["original"], f["proposed"], f["approved"], f["verified"]))
            original_count += len(original)
            proposed_count += len(original | proposed)
            approved_count += len(original | approved)
            verified_count += len(original | verified)
            if proposed - original and prop.status.name in (ProposalStatus.EN_REVISION, ProposalStatus.APROBADA, ProposalStatus.EXPORTADA, ProposalStatus.CERRADA):
                metadatos_enriquecidos += 1
            if prop.status.name == ProposalStatus.COINCIDENCIA_DUDOSA:
                pendientes_validacion += 1
            if prop.status.name == ProposalStatus.CERRADA:
                verified_total += 1
            missing_fields = set(TARGET_FIELDS) - (original | verified)
            if missing_fields:
                registros_incompletos += 1
            for name in missing_fields:
                missing[name] += 1
        porcentaje_completitud = round(verified_count / (6 * len(latest)) * 100, 1) if latest else None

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

        total_faltantes = sum(missing.values()) or 1
        labels = ["Abstract", "Palabras clave", "Derechos de acceso", "Financiamiento", "Área OCDE", "Área ODS"]
        colors = ["#00aea7", "#F57C00", "#E53935", "#1565C0", "#7B1FA2", "#2E7D32"]
        donut_data = [{"name": label, "value": round(missing[key] / total_faltantes * 100), "color": color}
                      for key, label, color in zip(TARGET_FIELDS, labels, colors)]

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

        recent_activity = []  # Auditoría global solo mediante MS3, con rol Admin.

        result = {
            "total_monitoreados": total_monitoreados,
            "total_repositorio": snapshot.get("total_revisados"),
            "publicaciones_con_propuesta": len(latest),
            "verificadas": verified_total,
            "completitud_ambito": "Últimas propuestas locales, valores originales y carga verificada",
            "registros_incompletos": snapshot.get("total_objetivo_incompletos") if snapshot.get("total_objetivo_incompletos") is not None else registros_incompletos,
            "registros_incompletos_ambito": "Escaneo de DSpace" if snapshot.get("total_objetivo_incompletos") is not None else "Últimas propuestas locales",
            "fecha_escaneo": snapshot.get("fecha"),
            "completitud_repositorio_escaneo": snapshot.get("completitud_objetivo"),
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
        raise HTTPException(503, "No se pudieron calcular las métricas actuales.")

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
        start_date = db.query(func.min(EnrichmentProposal.created_at)).scalar() or now - timedelta(days=30)
        period_label = "Histórico"
        num_buckets = 4
        bucket_days = max((now - start_date).total_seconds() / 86400 / 4, 1 / 24)
    else:
        start_date = now - timedelta(days=30)
        period_label = "Este mes"
        num_buckets = 4
        bucket_days = 30.0 / 4.0

    # Latest version per publication; period measures proposals updated in the period.
    ranked = db.query(EnrichmentProposal.id.label("id"), func.row_number().over(
        partition_by=EnrichmentProposal.id_dspace_item,
        order_by=EnrichmentProposal.proposal_number.desc()).label("rn")).subquery()
    from sqlalchemy.orm import selectinload, joinedload
    cohort = db.query(EnrichmentProposal).join(ranked, ranked.c.id == EnrichmentProposal.id).filter(ranked.c.rn == 1)
    if period != "all":
        cohort = cohort.filter(EnrichmentProposal.updated_at >= start_date)
    props = cohort.options(joinedload(EnrichmentProposal.status),
        selectinload(EnrichmentProposal.field_proposals), selectinload(EnrichmentProposal.jobs),
        selectinload(EnrichmentProposal.categories), selectinload(EnrichmentProposal.fundings)).all()
    total_monitoreados = len(props)
    enriched_ids, approved_ids, verified_ids = set(), set(), set()
    counts = {name: 0 for name in TARGET_FIELDS}
    pre_count = proposed_count = approved_count = verified_count = 0
    pendientes_val_total = pendientes_cola = total_procesados = 0
    for prop in props:
        state = prop.status.name
        f = completeness_fields(prop)
        original, proposed, approved, verified = map(set, (f["original"], f["proposed"], f["approved"], f["verified"]))
        pre_count += len(original)
        proposed_count += len(original | proposed)
        approved_count += len(original | approved)
        verified_count += len(original | verified)
        if state == ProposalStatus.COINCIDENCIA_DUDOSA: pendientes_val_total += 1
        if state == ProposalStatus.DETECTADA: pendientes_cola += 1
        if state not in (ProposalStatus.DETECTADA, ProposalStatus.EN_RECUPERACION, ProposalStatus.EN_CLASIFICACION):
            total_procesados += 1
        if proposed - original and state in (ProposalStatus.EN_REVISION, ProposalStatus.APROBADA, ProposalStatus.EXPORTADA, ProposalStatus.CERRADA):
            enriched_ids.add(prop.id_dspace_item)
        if state in (ProposalStatus.APROBADA, ProposalStatus.EXPORTADA, ProposalStatus.CERRADA):
            approved_ids.add(prop.id_dspace_item)
        if state == ProposalStatus.CERRADA:
            verified_ids.add(prop.id_dspace_item)
        for name in proposed - original:
            counts[name] += 1
    enriquecidos_total = len(enriched_ids)
    completos_total = len(approved_ids)
    tasa_exito_num = round(enriquecidos_total / total_procesados * 100, 1) if total_procesados else 0.0
    tasa_exito_str = f"{tasa_exito_num}%"
    history = db.query(ProposalStatusHistory).join(EnrichmentProposal, EnrichmentProposal.id == ProposalStatusHistory.id_proposal)
    if period != "all":
        history = history.filter(ProposalStatusHistory.changed_at >= start_date)
    total_aprobaciones = history.join(Status, Status.id == ProposalStatusHistory.to_status_id).filter(
        Status.name == ProposalStatus.APROBADA).with_entities(func.count(func.distinct(EnrichmentProposal.id_dspace_item))).scalar() or 0
    total_validaciones = history.filter(ProposalStatusHistory.trigger_event == "Validacion_manual").with_entities(
        func.count(func.distinct(EnrichmentProposal.id_dspace_item))).scalar() or 0
    names = ["Abstract", "Palabras clave", "Derechos de acceso", "Financiamiento", "Área OCDE", "Área ODS"]
    colors = ["#00aea7", "#F57C00", "#E53935", "#1565C0", "#7B1FA2", "#2E7D32"]
    total_fields = sum(counts.values()) or 1
    donut_data = [{"name": label, "count": counts[key], "value": round(counts[key] / total_fields * 100),
                   "color": color} for key, label, color in zip(TARGET_FIELDS, names, colors)]
    completeness = {name: round(100 * value / (6 * len(props)), 2) if props else None
                    for name, value in (("original", pre_count), ("proposed", proposed_count),
                                        ("approved", approved_count), ("verified", verified_count))}
    # 3. Actividad agrupada en 4 buckets cronológicos
    bucket_intervals = []
    for i in range(num_buckets):
        b_start = start_date + timedelta(days=i * bucket_days)
        b_end = start_date + timedelta(days=(i + 1) * bucket_days)
        bucket_intervals.append((b_start, b_end, f"Sem {i + 1}"))

    weekly_activity = []
    for b_start, b_end, b_label in bucket_intervals:
        cnt_det = db.query(func.count(func.distinct(EnrichmentProposal.id_dspace_item))).filter(
            EnrichmentProposal.created_at >= b_start, EnrichmentProposal.created_at < b_end).scalar() or 0
        def count_event(state):
            return db.query(func.count(func.distinct(EnrichmentProposal.id_dspace_item))).join(ProposalStatusHistory, ProposalStatusHistory.id_proposal == EnrichmentProposal.id).join(
                Status, Status.id == ProposalStatusHistory.to_status_id).filter(
                Status.name == state, ProposalStatusHistory.changed_at >= b_start,
                ProposalStatusHistory.changed_at < b_end).scalar() or 0
        weekly_activity.append({"week": b_label, "detectados": cnt_det,
                                "enriquecidos": count_event(ProposalStatus.EN_REVISION),
                                "aprobados": count_event(ProposalStatus.APROBADA)})

    llm_calls = 0
    llm_avg_ms = 0
    try:
        predicate = "" if period == "all" else " WHERE created_at >= :start"
        llm_calls = db.execute(text("SELECT count(*) FROM ms2_classification.llm_classification_log" + predicate), {"start": start_date}).scalar() or 0
        predicate = " WHERE execution_time_ms > 0" + ("" if period == "all" else " AND created_at >= :start")
        llm_avg_ms = db.execute(text("SELECT coalesce(round(avg(execution_time_ms)), 0) FROM ms2_classification.llm_classification_log" + predicate), {"start": start_date}).scalar() or 0
    except Exception:
        pass

    return {
        "completeness": completeness,
        "cohort": "Última propuesta por publicación; actualización en el periodo",
        "kpis": {
            "verified": len(verified_ids),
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
            "SELECT id_proposal, match_score FROM ms1_retrieval.candidate_match WHERE match_score IS NOT NULL"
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
                "SELECT id_item_enrichment, match_score FROM ms1_retrieval.candidate_match WHERE match_score IS NOT NULL"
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
    rec = d.get("metadatos_recuperados")
    if isinstance(rec, dict) and rec.get("max_score") is not None:
        try:
            return float(rec["max_score"])
        except (ValueError, TypeError):
            pass
    return scores.get(str(prop.id), scores.get(d.get("dspace_uuid")))


def _is_pending_validation(prop, score):
    return bool(prop.is_active and prop.status and prop.status.name == ProposalStatus.COINCIDENCIA_DUDOSA)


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

            confianza_pct = int(round(score * 100)) if score is not None else None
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
                "sintaxis": "Coincidencia bibliográfica dudosa; revisión requerida",
                "confianza": confianza_pct,
                "match_score": score,
                "orcid": item_orcid,
                "estado": "Pendiente de Validación",
                "detalle": (f"Puntaje de correspondencia: {confianza_pct}%. " if confianza_pct is not None else "Puntaje no disponible. ") + "La decisión depende de la coincidencia bibliográfica, no de la confianza del LLM.",
                "tipo_recurso": d.get("tipo_recurso"),
                "tipo_falencia": d.get("tipo_falencia"),
                "resumen_original": d.get("resumen_original"),
                "abstract_enriquecido": d.get("abstract_enriquecido") or rec.get("abstract"),
                "completitud": calculate_record_completitud(d)[0],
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

    item = lock_proposal(db, item)
    require_state(item, ProposalStatus.COINCIDENCIA_DUDOSA)
    # El actor de esta validación nunca puede ser suplantado mediante la query.
    user_id = claims["sub"]

    set_proposal_status(db, item, ProposalStatus.EN_CLASIFICACION, "Validacion_manual")
    item.updated_at = datetime.utcnow()
    db.flush()
    _DASHBOARD_STATS_CACHE["data"] = None
    d = proposal_to_queue_dict(item)

    enqueue_audit(db,
        user_id=user_id,
        item_id=str(item.id),
        action="Validar",
        new_value={"titulo": d.get("titulo"), "estado": "ENRIQUECIDO", "doi": d.get("doi"), "uuid": d.get("dspace_uuid")}
    )
    db.commit()


    return {
        "status": "VALIDATED",
        "id": str(item.id),
        "estado": d.get("estado"),
        "message": f"Registro #{item.id} validado; pendiente de clasificación y aprobación final."
    }

@router.post("/enrichment-queue/{item_id}/approve", dependencies=[Depends(require_curator_or_admin)])
async def approve_queue_item(
    item_id: str,
    user_id: Optional[str] = Query(None, description="ID del curador que aprueba"),
    db: Session = Depends(get_db),
    claims: dict = Depends(require_curator_or_admin),
):
    """
    Aprueba una publicación enriquecida en la cola (v4: Aprobada / SINCRONIZADO_DSPACE).
    """
    item = find_proposal_by_identifier(db, item_id)
    if not item:
        raise HTTPException(status_code=404, detail=f"No se encontró el registro #{item_id}")

    result = await MS4Orchestrator().apply_curation(db, item, claims["sub"], "Aprobar", **await live_curation_snapshot(db, item, "Aprobar"))
    if result["result"] != "APROBADA":
        raise HTTPException(409, "Propuesta invalidada por cambios en DSpace.")
    _DASHBOARD_STATS_CACHE["data"] = None
    return {"status": "APPROVED", "id": str(item.id), "estado": "COMPLETO"}


@router.get("/enrichment-queue/export-csv/preview", dependencies=[Depends(require_curator_or_admin)])
def preview_approved_queue_csv(db: Session = Depends(get_db)):
    orch = MS4Orchestrator()
    props = db.query(EnrichmentProposal).join(Status).filter(Status.name == ProposalStatus.APROBADA).all()
    rows = []
    for prop in props:
        orch.materialize_export_fields(db, prop)
        row = orch.csv_row(prop)
        if len(row) > 1:
            rows.append(row)
    columns = ["id"] + sorted({k for row in rows for k in row if k != "id"})
    # Preview does not change state or persist materialization.
    db.rollback()
    return {"status": "success", "total_exported": len(rows), "columns": columns, "rows": rows}


@router.post("/enrichment-queue/export-csv", dependencies=[Depends(require_curator_or_admin)])
async def export_approved_queue_csv(payload: Optional[dict] = None, db: Session = Depends(get_db),
                                    claims: dict = Depends(require_curator_or_admin)):
    checker = await live_export_checker(db)
    batches = MS4Orchestrator().export_csv_zero_empty_cells(db, checker, user_id=claims["sub"])
    return {"status": "success", "total_exported": sum(b["total_rows"] for b in batches), "batches": batches}


@router.post("/enrichment-queue/{item_id}/reject", dependencies=[Depends(require_curator_or_admin)])
async def reject_queue_item(
    item_id: str,
    payload: Optional[dict] = None,
    db: Session = Depends(get_db),
    claims: dict = Depends(require_curator_or_admin),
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

    reason = (payload or {}).get("reason") or "Rechazo de revisión humana"
    await MS4Orchestrator().apply_curation(db, item, claims["sub"], "Rechazar", rejection_reason=reason)
    _DASHBOARD_STATS_CACHE["data"] = None
    return {"status": "REJECTED", "id": str(item.id), "estado": "RECHAZADO", "reason": reason}


@router.post("/enrichment-queue/{item_id}/open", dependencies=[Depends(require_curator_or_admin)])
def open_queue_item_for_review(
    item_id: str,
    payload: Optional[dict] = None,
    db: Session = Depends(get_db),
    claims: dict = Depends(require_curator_or_admin),
):
    """Registra el evento 'Abrir' en AuditLog cuando un curador abre una propuesta para revisión."""
    item = find_proposal_by_identifier(db, item_id)
    if not item:
        raise HTTPException(status_code=404, detail="Ítem no encontrado en cola")

    user_id = claims["sub"]
    enqueue_audit(db,
        user_id=user_id,
        item_id=str(item.id),
        action="Abrir",
        new_value={"titulo": item.dspace_item.title if item.dspace_item else None},
    )
    db.commit()


    return {"status": "OPENED", "id": str(item.id)}


@router.post("/enrichment-queue/{item_id}/requeue", dependencies=[Depends(require_curator_or_admin)])
def requeue_item(
    item_id: str,
    payload: Optional[dict] = None,
    db: Session = Depends(get_db),
    claims: dict = Depends(require_curator_or_admin),
):
    """
    Devuelve manualmente un registro RECHAZADO o con ERROR al estado PENDIENTE (Detectada)
    creando una nueva propuesta activa en v4 si la anterior es terminal.
    """
    from services.orchestrator_service import MS4Orchestrator
    item = find_proposal_by_identifier(db, item_id)
    if not item:
        raise HTTPException(404, "Registro no encontrado")
    item = lock_proposal(db, item)
    if item.status.name in (ProposalStatus.RECHAZADA, ProposalStatus.INVALIDADA):
        originals = {fp.field_name: fp.original_dspace_value for fp in item.field_proposals
                     if fp.original_dspace_value is not None}
        target_prop, _ = MS4Orchestrator().handle_detection(
            db, item.dspace_item.uuid_dspace, title=item.dspace_item.title,
            doi=item.dspace_item.doi, force_reprocess=True, original_fields=originals,
            start_recovery=False, commit=False, trigger_event="Reencolado_nueva_propuesta")
        if target_prop is None:
            raise InvalidStateTransitionError("Ya existe una propuesta activa.")
        for fp in item.field_proposals:
            if fp.field_name in ("tipo_recurso", "tipo_falencia"):
                upsert_field_proposal(db, target_prop, fp.field_name,
                                      proposed_value=fp.proposed_value, source=fp.source)
    else:
        require_state(item, ProposalStatus.EN_REVISION, ProposalStatus.DETECTADA)
        if item.status.name == ProposalStatus.EN_REVISION and not any(j.status == "Fallido" for j in item.jobs):
            raise InvalidStateTransitionError("Solo se reencolan propuestas rechazadas, invalidadas o con error.")
        # Restart explicitly failed stages with fresh retry budgets, keeping the old jobs.
        for stage in {j.stage for j in item.jobs if j.status == "Fallido"}:
            if stage in ("Recuperacion", "Clasificacion"):
                db.add(Job(id_proposal=item.id, stage=stage, status="Pendiente"))
        set_proposal_status(db, item, ProposalStatus.DETECTADA, "Reencolado_manual")
        target_prop = item

    db.flush()
    d = proposal_to_queue_dict(target_prop)

    user_id = claims["sub"]
    enqueue_audit(db,
        user_id=user_id,
        item_id=str(target_prop.id),
        action="Reencolar",
        new_value={"titulo": d.get("titulo"), "estado": "PENDIENTE", "doi": d.get("doi")}
    )
    db.commit()


    return {"status": "REQUEUED", "id": str(target_prop.id), "estado": "PENDIENTE"}

@router.get("/notifications")
def notifications(limit: int = Query(20, ge=1, le=50), db: Session = Depends(get_db),
                  claims: dict = Depends(require_any_authenticated)):
    from services.operational_notifications import list_operational_notifications
    return list_operational_notifications(db, claims, limit)


@router.get("/curation-catalog", dependencies=[Depends(require_curator_or_admin)])
async def curation_catalog():
    """Authenticated proxy; MS2 remains internal and its credentials never reach the browser."""
    client = MS4Orchestrator().ms2
    try:
        return {scheme: await client.get_categories(scheme) for scheme in ("OCDE", "ODS")}
    except Exception:
        raise HTTPException(503, "No se pudo consultar el catálogo de clasificación.")


@router.patch("/enrichment-queue/{item_id}", dependencies=[Depends(require_curator_or_admin)])
async def edit_queue_item(
    item_id: str,
    payload: dict,
    db: Session = Depends(get_db),
    claims: dict = Depends(require_curator_or_admin),
):
    """
    Edita los metadatos recuperados de un ítem enriquecido antes de aprobarlo.
    Las clasificaciones se editan mediante códigos del catálogo controlado de MS2.
    """
    item = find_proposal_by_identifier(db, item_id)
    if not item:
        raise HTTPException(status_code=404, detail=f"No se encontró el registro #{item_id}")

    mapping = {"doi": "dc.identifier.doi", "abstract_enriquecido": "dc.description.abstract",
               "valor": "dc.description.abstract", "palabras_clave": "dc.subject",
               "derechos_acceso": "dc.rights.accessRights", "licencia": "dc.rights.uri",
               "fuente_financiamiento": "dc.description.sponsorship", "area_ocde": "area_ocde", "area_ods": "area_ods"}
    fields = {mapping[k]: v for k, v in payload.items() if k in mapping}
    approve_after = payload.get("approve", True)
    if not isinstance(approve_after, bool):
        raise HTTPException(422, "approve debe ser booleano.")
    decision = "Editar" if approve_after else "Guardar"
    result = await MS4Orchestrator().apply_curation(db, item, claims["sub"], decision, edited_fields=fields,
        **await live_curation_snapshot(db, item, decision))
    if result["result"] == "INVALIDADA":
        raise HTTPException(409, "Propuesta invalidada por cambios en DSpace.")
    _DASHBOARD_STATS_CACHE["data"] = None
    return {"status": "EDITED_AND_APPROVED" if approve_after else "EDITED", "id": str(item.id),
            "estado": "COMPLETO" if approve_after else "ENRIQUECIDO"}


@router.post("/enrich/{item_id}", dependencies=[Depends(require_curator_or_admin)])
async def enrich_item(
    item_id: str,
    classify_with_ai: bool = Query(True, description="Ejecutar clasificación temática OCDE y ODS con IA (Ollama)"),
    db: Session = Depends(get_db),
    claims: dict = Depends(require_curator_or_admin),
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
    resultado = await service.enrich_item_by_id(item_id, db, classify_with_ai=classify_with_ai, actor_id=claims["sub"])
    if not resultado:
        raise HTTPException(status_code=404, detail=f"No se encontró el registro con ID {item_id} en la cola de enriquecimiento.")
    return resultado

@router.post("/enrich-by-uuid/{dspace_uuid}", dependencies=[Depends(require_curator_or_admin)])
async def enrich_item_by_uuid(
    dspace_uuid: str,
    classify_with_ai: bool = Query(True, description="Ejecutar clasificación temática OCDE y ODS con IA (Ollama)"),
    db: Session = Depends(get_db),
    claims: dict = Depends(require_curator_or_admin),
):
    """
    Enriquece un ítem individual de la cola por su UUID de DSpace.
    """
    from services.enrichment_service import EnrichmentService
    service = EnrichmentService()
    resultado = await service.enrich_item_by_uuid(dspace_uuid, db, classify_with_ai=classify_with_ai, actor_id=claims["sub"])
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
    raise HTTPException(410, "Utilice /dspace/classify-excel para evaluaciones aisladas sin modificar propuestas.")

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
    raise HTTPException(410, "El borrado masivo está deshabilitado para preservar el historial.")

@router.get("/download-vriic-sample", dependencies=[Depends(require_admin)])
def download_vriic_sample(
    filename: str = Query("muestra_clasificaciones_vriic.xlsx", description="Nombre del archivo a descargar")
):
    """
    Descarga directamente el archivo Excel generado para la validación de la VRIIC.
    """
    import os
    from fastapi.responses import FileResponse
    file_path = workbook_path(filename)
    if not file_path.is_file():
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
    safe_name = workbook_path(input_filename).name
    out_filename = safe_name if overwrite else f"clasificado_{safe_name}"
    output_disk_path: Optional[str] = None

    if "multipart/form-data" in content_type:
        form = await request.form()
        upload = form.get("file")
        if upload is None or not hasattr(upload, "read"):
            raise HTTPException(status_code=400, detail="Debe adjuntar el archivo Excel en el campo 'file'.")
        excel_bytes = await upload.read()
        if getattr(upload, "filename", None):
            base_up = workbook_path(str(upload.filename)).name
            out_filename = base_up if overwrite else f"clasificado_{base_up}"
    else:
        body_bytes = await request.body()
        if body_bytes:
            excel_bytes = body_bytes
        else:
            found_path = workbook_path(safe_name)
            if not found_path.is_file():
                raise HTTPException(404, "Archivo Excel no encontrado")
            if found_path.stat().st_size > 16 * 1024 * 1024:
                raise HTTPException(413, "Archivo demasiado grande")
            with open(found_path, "rb") as f_in:
                excel_bytes = f_in.read()
            output_disk_path = str(found_path if overwrite else workbook_path(out_filename))

    if not excel_bytes:
        raise HTTPException(status_code=400, detail="El archivo Excel recibido está vacío.")

    validate_workbook(excel_bytes)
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
    batch_size: int = Query(10, ge=1, le=50, description="Tamaño de lote para procesamiento"),
    curator_name: Optional[str] = Query(None, description="Nombre del curador si la ejecución es manual desde la UI"),
    curator_id: Optional[str] = Query(None, description="Identificador legado"),
    claims: dict = Depends(require_admin)
):
    """
    Inicia la campaña de enriquecimiento en segundo plano.
    Puede ejecutarse autónomamente según calendario o bajo demanda por un curador en cualquier momento del año.
    """
    try:
        from services.campaign_service import campaign_manager
    except ImportError:
        from campaign_service import campaign_manager
    
    curator_user = {"name": claims.get("name"), "id": claims["sub"]}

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

