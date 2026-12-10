import asyncio
import os
import sys
import uuid
from sqlalchemy import func, and_, case
from datetime import datetime
from typing import Optional, List, Dict, Any
from sqlalchemy.orm import Session

_MS4_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
_MICRO_SERVICES_DIR = os.path.abspath(os.path.join(_MS4_DIR, ".."))
for _path in (_MS4_DIR, _MICRO_SERVICES_DIR):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from models import (
    DSpaceItem, EnrichmentProposal, Status, ProposalStatus,
    FieldProposal, ProposalFunding, ItemCategory, Job
)
from clients.ms_clients import MS1Client, MS2Client
from services.dspace_service import normalize_license
from services.proposal_adapter import (
    set_proposal_status, upsert_field_proposal, get_field_proposal,
    find_proposal_by_identifier, proposal_to_queue_dict, upsert_item_categories
)

class EnrichmentService:
    """
    Servicio encargado de enriquecer las publicaciones de la cola DSpaceEnrichmentQueue.
    Fase 1: Consulta a fuentes académicas (OpenAlex, CrossRef, Semantic Scholar, Europe PMC, etc.)
            para recuperar abstract, palabras clave, fuentes de financiamiento y derechos de acceso.
    Fase 2: Clasificación temática con IA (Ollama / LLaMA 3.2) para asignar áreas OCDE y ODS.
    """

    def __init__(self):
        self.ms1_client = MS1Client()
        self.ms2_client = MS2Client()

    async def enrich_item(self, item: EnrichmentProposal, db: Session, classify_with_ai: bool = True) -> Dict[str, Any]:
        """
        Ejecuta el pipeline completo de enriquecimiento para una propuesta EnrichmentProposal (esquema v4).
        """
        dspace_item = item.dspace_item
        dspace_uuid = dspace_item.uuid_dspace if dspace_item else ""
        titulo = dspace_item.title if dspace_item else None
        doi = dspace_item.doi if dspace_item else None

        set_proposal_status(db, item, ProposalStatus.EN_RECUPERACION, "Inicio_enriquecimiento")
        job = Job(id_proposal=item.id, stage="Recuperacion", status="En_Progreso", retry_count=1)
        db.add(job)
        item.updated_at = datetime.utcnow()
        db.commit()

        existing_dict = proposal_to_queue_dict(item)
        fuentes_utilizadas = set()
        abstract_encontrado: Optional[str] = None
        keywords_acumuladas = set()
        financiamiento_acumulado = set()
        derechos_acceso: Optional[str] = existing_dict.get("derechos_acceso")
        licencia_encontrada: Optional[str] = existing_dict.get("licencia")
        doi_encontrado: Optional[str] = doi
        area_ocde_val = existing_dict.get("area_ocde")
        area_ods_val = existing_dict.get("area_ods")

        t_start = datetime.utcnow()
        try:
            item_uuid = item.id

            prev_meta = existing_dict.get("metadatos_recuperados") if isinstance(existing_dict.get("metadatos_recuperados"), dict) else {}
            excluded_dois = list(prev_meta.get("excluded_dois") or [])
            excluded_titles = list(prev_meta.get("excluded_titles") or [])
            excluded_sources = list(prev_meta.get("excluded_sources") or [])

            max_score = 0.0
            res_ms1 = None
            ms1_failed = False
            ms2_failed = False
            try:
                res_ms1 = await self.ms1_client.retrieve(
                    item_id=item_uuid,
                    doi=doi,
                    title=titulo,
                    excluded_dois=excluded_dois,
                    excluded_titles=excluded_titles,
                    excluded_sources=excluded_sources
                )
                consolidated = res_ms1.get("consolidated", {})
                best_source = res_ms1.get("best_source")
                max_score = float(res_ms1.get("max_score", 0.0) or 0.0)
                if consolidated.get("abstract"):
                    abstract_encontrado = str(consolidated["abstract"]).strip()
                if consolidated.get("author_keywords"):
                    kw_list = consolidated["author_keywords"]
                    if isinstance(kw_list, list):
                        keywords_acumuladas.update([str(k).strip() for k in kw_list if str(k).strip()])
                    elif isinstance(kw_list, str):
                        keywords_acumuladas.update([k.strip() for k in kw_list.split(",") if k.strip()])
                if consolidated.get("funding_agency"):
                    financiamiento_acumulado.add(str(consolidated["funding_agency"]).strip())
                if consolidated.get("oa_status"):
                    derechos_acceso = str(consolidated["oa_status"]).strip()
                if consolidated.get("license"):
                    licencia_encontrada = normalize_license(str(consolidated["license"]).strip())
                elif res_ms1.get("license"):
                    licencia_encontrada = normalize_license(str(res_ms1["license"]).strip())
                if consolidated.get("doi") and not doi:
                    doi_encontrado = str(consolidated["doi"]).strip()
                if best_source:
                    fuentes_utilizadas.add(best_source)
                if consolidated.get("abstract_source"):
                    fuentes_utilizadas.add(consolidated["abstract_source"])
            except Exception as e_ms1:
                ms1_failed = True
                print(f"[EnrichmentService] Error consultando MS1: {e_ms1}")

            if not abstract_encontrado and titulo and len(titulo.strip()) > 5:
                try:
                    import httpx
                    clean_t = titulo.strip()
                    url_ss = "https://api.semanticscholar.org/graph/v1/paper/search/match"
                    async with httpx.AsyncClient() as http_c:
                        resp_ss = await http_c.get(
                            url_ss,
                            params={"query": clean_t, "fields": "title,authors,year,externalIds,url,abstract,s2FieldsOfStudy,openAccessPdf"},
                            headers={"User-Agent": "AgenteIA-DSpace/3.0 (mailto:agente_ia@usach.cl)"},
                            timeout=10.0
                        )
                        if resp_ss.status_code == 200:
                            data_ss = resp_ss.json()
                            item_ss = data_ss.get("data", [data_ss])[0] if isinstance(data_ss.get("data"), list) and data_ss.get("data") else data_ss
                            ss_doi = str((item_ss or {}).get("externalIds", {}).get("DOI") or "").strip().lower()
                            ss_title = str((item_ss or {}).get("title") or "").strip().lower()
                            is_ss_excluded = (
                                (ss_doi and ss_doi in {d.strip().lower() for d in excluded_dois})
                                or (ss_title and ss_title in {t.strip().lower() for t in excluded_titles})
                                or ("semanticscholar" in {s.strip().lower() for s in excluded_sources})
                            )
                            if item_ss and not is_ss_excluded and item_ss.get("abstract"):
                                abstract_encontrado = str(item_ss["abstract"]).strip()
                                fuentes_utilizadas.add("semanticscholar")
                                if not doi and item_ss.get("externalIds", {}).get("DOI"):
                                    doi_encontrado = item_ss["externalIds"]["DOI"]
                                if item_ss.get("s2FieldsOfStudy"):
                                    for f in item_ss["s2FieldsOfStudy"]:
                                        if isinstance(f, dict) and f.get("category"):
                                            keywords_acumuladas.add(f["category"])
                except Exception as e_ss_fb:
                    print(f"[EnrichmentService] Nota: Fallback coincidencia exacta Semantic Scholar no disponible: {e_ss_fb}")

            if classify_with_ai:
                abstract_para_llm = abstract_encontrado or existing_dict.get("abstract_enriquecido") or existing_dict.get("resumen_original")
                if titulo or abstract_para_llm:
                    set_proposal_status(db, item, ProposalStatus.EN_CLASIFICACION, "Inicio_clasificacion_MS2")
                    try:
                        res_ms2 = await self.ms2_client.classify(
                            item_id=item_uuid,
                            title=titulo,
                            abstract=abstract_para_llm,
                            keywords=", ".join(keywords_acumuladas) if keywords_acumuladas else None
                        )
                        if res_ms2.get("ocde_categories"):
                            area_ocde_val = res_ms2["ocde_categories"]
                        elif res_ms2.get("area_ocde"):
                            area_ocde_val = res_ms2["area_ocde"] if isinstance(res_ms2["area_ocde"], list) else [res_ms2["area_ocde"]]
                        if res_ms2.get("ods_categories"):
                            area_ods_val = res_ms2["ods_categories"]
                        elif res_ms2.get("area_ods"):
                            area_ods_val = res_ms2["area_ods"] if isinstance(res_ms2["area_ods"], list) else [res_ms2["area_ods"]]
                    except Exception as e_ms2:
                        ms2_failed = True
                        print(f"[EnrichmentService] Error consultando MS2: {e_ms2}")

            src_label = ", ".join(sorted(fuentes_utilizadas)) if fuentes_utilizadas else None
            if abstract_encontrado:
                upsert_field_proposal(db, item, "dc.description.abstract", proposed_value=abstract_encontrado, source=src_label or "MS1", rule_applied="prioridad_abstract")
            if keywords_acumuladas:
                upsert_field_proposal(db, item, "dc.subject", proposed_value=list(sorted(keywords_acumuladas)), source=src_label or "MS1", rule_applied="palabras_clave_autor")
            if financiamiento_acumulado or (isinstance(res_ms1, dict) and (res_ms1.get("consolidated") or {}).get("funders")):
                cons_funders = (res_ms1.get("consolidated") or {}).get("funders") or [] if isinstance(res_ms1, dict) else []
                if cons_funders:
                    for f in cons_funders:
                        ag = f.get("agency") if isinstance(f, dict) else None
                        if ag:
                            db.add(ProposalFunding(
                                id_proposal=item.id,
                                funding_agency=str(ag)[:255],
                                funding_id=str(f.get("funding_id"))[:100] if f.get("funding_id") else None,
                                funding_grant_number=str(f.get("grant_number"))[:100] if f.get("grant_number") else None,
                                source=(src_label or "Crossref/OpenAlex")[:100],
                            ))
                else:
                    for ag in sorted(financiamiento_acumulado):
                        db.add(ProposalFunding(
                            id_proposal=item.id,
                            funding_agency=ag[:255],
                            source=(src_label or "Crossref/OpenAlex")[:100],
                        ))
            if derechos_acceso:
                upsert_field_proposal(db, item, "dc.rights.accessRights", proposed_value=derechos_acceso, source=src_label or "Unpaywall")
            if licencia_encontrada:
                upsert_field_proposal(db, item, "dc.rights.uri", proposed_value=licencia_encontrada, source=src_label or "Unpaywall")
            if doi_encontrado and dspace_item and not dspace_item.doi:
                dspace_item.doi = doi_encontrado
            if area_ocde_val is not None:
                upsert_item_categories(db, item.id, "OCDE", area_ocde_val, origin="LLM")
            if area_ods_val is not None:
                upsert_item_categories(db, item.id, "ODS", area_ods_val, origin="LLM")

            t_total_seconds = max(0.05, (datetime.utcnow() - t_start).total_seconds())
            t_total_ms = int(t_total_seconds * 1000)

            updated_dict = proposal_to_queue_dict(item)
            metadatos_recuperados_payload = {
                "abstract": updated_dict.get("abstract_enriquecido"),
                "keywords": updated_dict.get("palabras_clave"),
                "funding": updated_dict.get("fuente_financiamiento"),
                "access_rights": updated_dict.get("derechos_acceso"),
                "license": updated_dict.get("licencia") or licencia_encontrada,
                "doi": dspace_item.doi if dspace_item else doi_encontrado,
                "sources": list(sorted(fuentes_utilizadas)) if fuentes_utilizadas else [],
                "area_ocde": area_ocde_val,
                "area_ods": area_ods_val,
                "max_score": max_score,
                "tiempo_ejecucion_ms": t_total_ms,
                "tiempo_ejecucion_segundos": round(t_total_seconds, 2),
                "recovered_at": datetime.utcnow().isoformat()
            }
            if isinstance(res_ms1, dict):
                if res_ms1.get("best_source"):
                    metadatos_recuperados_payload["best_source"] = res_ms1.get("best_source")
                if res_ms1.get("candidate_matches"):
                    metadatos_recuperados_payload["candidate_matches"] = res_ms1.get("candidate_matches")
                elif res_ms1.get("consolidated"):
                    metadatos_recuperados_payload["consolidated"] = res_ms1.get("consolidated")

            if excluded_dois:
                metadatos_recuperados_payload["excluded_dois"] = excluded_dois
            if excluded_titles:
                metadatos_recuperados_payload["excluded_titles"] = excluded_titles
            if excluded_sources:
                metadatos_recuperados_payload["excluded_sources"] = excluded_sources

            upsert_field_proposal(db, item, "metadatos_recuperados", proposed_value=metadatos_recuperados_payload, source=src_label)

            ms1_outcome = res_ms1.get("outcome") if isinstance(res_ms1, dict) else None
            has_recovered_metadata = bool(
                abstract_encontrado
                or keywords_acumuladas
                or financiamiento_acumulado
                or derechos_acceso
                or licencia_encontrada
                or area_ocde_val
                or area_ods_val
                or updated_dict.get("abstract_enriquecido")
            )
            if ms1_outcome == "COINCIDENCIA_DUDOSA" or (max_score > 0.0 and max_score < 0.8):
                set_proposal_status(db, item, ProposalStatus.COINCIDENCIA_DUDOSA, "Match_dudoso")
                job.status = "Completado"
                job.last_error = None
            elif has_recovered_metadata:
                set_proposal_status(db, item, ProposalStatus.EN_REVISION, "Enriquecido_para_revision")
                job.status = "Completado"
                job.last_error = None
            elif ms1_failed or ms2_failed:
                set_proposal_status(db, item, ProposalStatus.DETECTADA, "Reencolado_por_error_servicio")
                job.status = "Fallido"
                job.last_error = "Error temporal consultando MS1/MS2 sin metadatos recuperados; reencolado a pendiente."
            else:
                set_proposal_status(db, item, ProposalStatus.EN_REVISION, "Sin_datos_revision_manual")
                job.status = "Completado"
                job.last_error = None

        except Exception as e:
            db.rollback()
            job_err = db.query(Job).filter(Job.id == job.id).first()
            if job_err:
                job_err.status = "Fallido"
                job_err.last_error = str(e)
            print(f"Error general enriqueciendo propuesta {item.id} ({dspace_uuid}): {e}")
            try:
                if item.status and item.status.name in (ProposalStatus.EN_RECUPERACION, ProposalStatus.EN_CLASIFICACION):
                    set_proposal_status(db, item, ProposalStatus.DETECTADA, "Error_enriquecimiento_reencolado")
            except Exception:
                pass

        item.updated_at = datetime.utcnow()
        db.commit()
        db.refresh(item)

        res_dict = proposal_to_queue_dict(item)
        res_dict["tiene_abstract"] = bool(res_dict.get("abstract_enriquecido"))
        return res_dict

    async def enrich_item_by_id(self, item_id: Any, db: Session, classify_with_ai: bool = True) -> Optional[Dict[str, Any]]:
        item = find_proposal_by_identifier(db, item_id)
        if not item:
            return None
        return await self.enrich_item(item, db, classify_with_ai=classify_with_ai)

    async def enrich_item_by_uuid(self, dspace_uuid: str, db: Session, classify_with_ai: bool = True) -> Optional[Dict[str, Any]]:
        item = find_proposal_by_identifier(db, dspace_uuid)
        if not item:
            return None
        return await self.enrich_item(item, db, classify_with_ai=classify_with_ai)

    async def enrich_batch(self, limit: int = 5, estado_filtro: str = "PENDIENTE", classify_with_ai: bool = True, db: Optional[Session] = None) -> Dict[str, Any]:
        if db is None:
            raise ValueError("Se requiere una sesión de base de datos válida.")
        from services.proposal_adapter import UI_TO_V4_ESTADOS
        filtro_upper = str(estado_filtro).upper()
        if filtro_upper == "PENDIENTE":
            target_states = [
                ProposalStatus.EN_RECUPERACION,
                ProposalStatus.EN_CLASIFICACION,
                ProposalStatus.DETECTADA,
            ]
        else:
            target_states = UI_TO_V4_ESTADOS.get(filtro_upper, [ProposalStatus.DETECTADA])
        in_progress_priority = case(
            (Status.name.in_([ProposalStatus.EN_RECUPERACION, ProposalStatus.EN_CLASIFICACION]), 0),
            else_=1,
        )
        items = (
            db.query(EnrichmentProposal)
            .join(Status)
            .filter(Status.name.in_(target_states))
            .order_by(in_progress_priority.asc(), EnrichmentProposal.created_at.asc())
            .limit(limit)
            .all()
        )

        resultados = []
        for it in items:
            res = await self.enrich_item(it, db, classify_with_ai=classify_with_ai)
            resultados.append(res)
            # Pequeña pausa de cortesía entre llamadas
            await asyncio.sleep(0.5)

        completos = sum(1 for r in resultados if r.get("estado") == "COMPLETO")
        enriquecidos_fuentes = sum(1 for r in resultados if r.get("estado") == "ENRIQUECIDO_FUENTES")
        clasificados_llm = sum(1 for r in resultados if r.get("estado") == "CLASIFICADO_LLM")
        no_encontrados = sum(1 for r in resultados if r.get("estado") == "NO_ENCONTRADO")
        errores = sum(1 for r in resultados if r.get("estado") == "ERROR")

        return {
            "total_procesados": len(resultados),
            "resumen": {
                "completos": completos,
                "enriquecidos_fuentes": enriquecidos_fuentes,
                "clasificados_llm": clasificados_llm,
                "no_encontrados": no_encontrados,
                "errores": errores
            },
            "items": resultados
        }

    async def generate_vriic_sample(
        self,
        db: Session,
        sample_size: int = 35,
        output_filename: str = "muestra_clasificaciones_vriic.xlsx",
        force_reclassify: bool = False
    ) -> Dict[str, Any]:
        """
        Extrae una muestra de publicaciones desde 'dspace_enrichment_queue' que tengan título y resumen original,
        las clasifica en áreas OCDE y ODS usando el LLM (Ollama / LLaMA 3.2),
        persiste las clasificaciones en la base de datos (con su uuid, título y resumen)
        y exporta la muestra formateada en un archivo Excel en la raíz del proyecto para validación con la VRIIC.
        Si force_reclassify=True, ignora clasificaciones previas y vuelve a clasificarlas desde cero con el LLM.
        """
        
        candidatos = (
            db.query(EnrichmentProposal)
            .join(DSpaceItem)
            .join(FieldProposal)
            .filter(
                DSpaceItem.title.isnot(None),
                func.length(DSpaceItem.title) > 5,
                FieldProposal.field_name == "dc.description.abstract",
                FieldProposal.original_dspace_value.isnot(None),
                func.length(FieldProposal.original_dspace_value) > 20,
                ~FieldProposal.original_dspace_value.in_(["No disponible", "Sin resumen", "[No abstract available]"]),
            )
            .order_by(EnrichmentProposal.updated_at.desc())
            .limit(sample_size)
            .all()
        )

        if not candidatos:
            raise Exception("No se encontraron publicaciones con título y resumen original en las propuestas v4.")

        clasificados_nuevos = 0
        ya_clasificados = 0

        for item in candidatos:
            item_dict = proposal_to_queue_dict(item)
            necesita_clasificar_ocde = force_reclassify or not item_dict.get("area_ocde")
            necesita_clasificar_ods = force_reclassify or not item_dict.get("area_ods")

            if necesita_clasificar_ocde or necesita_clasificar_ods:
                abstract_para_llm = item_dict.get("abstract_enriquecido") or item_dict.get("resumen_original")
                kw_val = item_dict.get("palabras_clave")
                keywords_str = ", ".join(kw_val) if isinstance(kw_val, list) else (str(kw_val) if kw_val else None)

                try:
                    res_ms2 = await self.ms2_client.classify(
                        item_id=item.id,
                        title=item_dict.get("titulo"),
                        abstract=abstract_para_llm,
                        keywords=keywords_str
                    )
                    if necesita_clasificar_ocde:
                        if res_ms2.get("ocde_categories"):
                            upsert_item_categories(db, item.id, "OCDE", res_ms2["ocde_categories"], origin="LLM")
                        elif res_ms2.get("area_ocde"):
                            val = res_ms2["area_ocde"] if isinstance(res_ms2["area_ocde"], list) else [res_ms2["area_ocde"]]
                            upsert_item_categories(db, item.id, "OCDE", val, origin="LLM")
                    if necesita_clasificar_ods:
                        if res_ms2.get("ods_categories"):
                            upsert_item_categories(db, item.id, "ODS", res_ms2["ods_categories"], origin="LLM")
                        elif res_ms2.get("area_ods"):
                            val = res_ms2["area_ods"] if isinstance(res_ms2["area_ods"], list) else [res_ms2["area_ods"]]
                            upsert_item_categories(db, item.id, "ODS", val, origin="LLM")
                except Exception as e_ms2:
                    print(f"Error clasificando en MS2 para {item_dict.get('dspace_uuid') or item.id}: {e_ms2}")

                set_proposal_status(db, item, ProposalStatus.EN_REVISION, "Clasificacion_muestra_VRIIC")
                item.updated_at = datetime.utcnow()
                db.commit()
                db.refresh(item)
                clasificados_nuevos += 1
                await asyncio.sleep(0.1)
            else:
                ya_clasificados += 1

        # 3. Generar el archivo Excel
        try:
            import openpyxl
            from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
            from openpyxl.utils import get_column_letter
        except ImportError:
            raise RuntimeError("openpyxl no está instalado en el entorno. Instálalo con `pip install openpyxl` para exportar a Excel.")

        wb = openpyxl.Workbook()
        ws = wb.active
        assert ws is not None
        ws.title = "Muestra VRIIC"
        ws.views.sheetView[0].showGridLines = True

        # Estilos visuales institucionales
        fuente_titulo = Font(name="Calibri", size=14, bold=True, color="002060")
        fuente_subtitulo = Font(name="Calibri", size=10, italic=True, color="595959")
        fuente_header = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
        fuente_datos = Font(name="Calibri", size=9)
        
        fill_header = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
        fill_header_vriic = PatternFill(start_color="2F5597", end_color="2F5597", fill_type="solid")
        fill_par = PatternFill(start_color="F2F5F9", end_color="F2F5F9", fill_type="solid")
        fill_impar = PatternFill(start_color="FFFFFF", end_color="FFFFFF", fill_type="solid")
        
        borde_fino = Border(
            left=Side(style="thin", color="D9D9D9"),
            right=Side(style="thin", color="D9D9D9"),
            top=Side(style="thin", color="D9D9D9"),
            bottom=Side(style="thin", color="D9D9D9")
        )

        align_center = Alignment(horizontal="center", vertical="top", wrap_text=True)
        align_left = Alignment(horizontal="left", vertical="top", wrap_text=True)

        # Encabezado institucional
        ws.merge_cells("A1:N1")
        ws["A1"] = "MUESTRA DE CLASIFICACIÓN DE PUBLICACIONES (ÁREAS OCDE Y ODS) - VALIDACIÓN VRIIC"
        ws["A1"].font = fuente_titulo
        ws["A1"].alignment = Alignment(horizontal="left", vertical="center")

        ws.merge_cells("A2:N2")
        ws["A2"] = f"Generado: {datetime.now().strftime('%Y-%m-%d %H:%M')} | Modelo: LLaMA 3.2 (Ollama) | Total Muestra: {len(candidatos)} publicaciones | Fuente: Base de datos dspace_enrichment_queue"
        ws["A2"].font = fuente_subtitulo
        ws["A2"].alignment = Alignment(horizontal="left", vertical="center")

        headers = [
            "N°",
            "UUID DSpace",
            "DOI",
            "Título de la Publicación",
            "Resumen (Abstract Original)",
            "Código Disciplina OCDE",
            "Área / Disciplina OCDE",
            "Justificación OCDE (Modelo)",
            "Código ODS",
            "Nombre ODS",
            "Justificación ODS (Modelo)",
            "Validación VRIIC - OCDE",
            "Validación VRIIC - ODS",
            "Observaciones VRIIC"
        ]

        ws.append([]) # Fila 3 en blanco
        ws.append(headers) # Fila 4
        
        header_row_idx = 4
        for col_idx, col_name in enumerate(headers, 1):
            cell = ws.cell(row=header_row_idx, column=col_idx)
            cell.font = fuente_header
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            if "VRIIC" in col_name:
                cell.fill = fill_header_vriic
            else:
                cell.fill = fill_header
            cell.border = borde_fino
        
        ws.row_dimensions[header_row_idx].height = 28

        # Llenar datos de cada publicación
        for idx, item in enumerate(candidatos, 1):
            item_dict = proposal_to_queue_dict(item)
            # Parsear OCDE de manera defensiva (soporta lista de dicts, lista de strings, dict único o string)
            cods, noms, justs = [], [], []
            raw_ocde = item_dict.get("area_ocde")
            if isinstance(raw_ocde, str):
                try:
                    import json
                    parsed = json.loads(raw_ocde)
                    if isinstance(parsed, (list, dict)):
                        raw_ocde = parsed
                except Exception:
                    pass
            if isinstance(raw_ocde, dict):
                raw_ocde = [raw_ocde]
            elif raw_ocde and not isinstance(raw_ocde, list):
                raw_ocde = [str(raw_ocde)]

            if raw_ocde and isinstance(raw_ocde, list):
                for c in raw_ocde:
                    if isinstance(c, dict):
                        cod = str(c.get("codigo_disciplina") or c.get("codigo_area") or "").strip()
                        nom = str(c.get("nombre_disciplina") or c.get("nombre_area") or "").strip()
                        just = str(c.get("justificacion") or "").strip()
                    elif isinstance(c, str):
                        c_str = c.strip()
                        if " - " in c_str:
                            parts = c_str.split(" - ", 1)
                            cod = parts[0].strip()
                            nom = parts[1].strip()
                        elif " " in c_str and c_str[0].isdigit():
                            parts = c_str.split(None, 1)
                            cod = parts[0].strip()
                            nom = parts[1].strip()
                        else:
                            cod = ""
                            nom = c_str
                        just = ""
                    else:
                        cod, nom, just = "", str(c), ""

                    if cod: cods.append(cod)
                    if nom: noms.append(nom)
                    if just: justs.append(just)

            cod_ocde_str = "\n".join(cods)
            nom_ocde_str = "\n".join(noms)
            just_ocde_str = "\n---\n".join([j for j in justs if j])

            # Parsear ODS de manera defensiva (soporta lista de dicts, lista de strings, dict único o string)
            nums, noms_ods, justs_ods = [], [], []
            raw_ods = item_dict.get("area_ods")
            if isinstance(raw_ods, str):
                try:
                    import json
                    parsed = json.loads(raw_ods)
                    if isinstance(parsed, (list, dict)):
                        raw_ods = parsed
                except Exception:
                    pass
            if isinstance(raw_ods, dict):
                raw_ods = [raw_ods]
            elif raw_ods and not isinstance(raw_ods, list):
                raw_ods = [str(raw_ods)]

            if raw_ods and isinstance(raw_ods, list):
                for o in raw_ods:
                    if isinstance(o, dict):
                        num = str(o.get("numero_ods") or "").strip()
                        nom = str(o.get("nombre_ods") or "").strip()
                        just = str(o.get("justificacion") or "").strip()
                        if num and not num.upper().startswith("ODS"):
                            num = f"ODS {num}"
                    elif isinstance(o, str):
                        o_str = o.strip()
                        if ":" in o_str:
                            parts = o_str.split(":", 1)
                            num = parts[0].strip()
                            nom = parts[1].strip()
                        elif " - " in o_str:
                            parts = o_str.split(" - ", 1)
                            num = parts[0].strip()
                            nom = parts[1].strip()
                        else:
                            num = ""
                            nom = o_str
                        just = ""
                    else:
                        num, nom, just = "", str(o), ""

                    if num: nums.append(num)
                    if nom: noms_ods.append(nom)
                    if just: justs_ods.append(just)

            num_ods_str = "\n".join(nums)
            nom_ods_str = "\n".join(noms_ods)
            just_ods_str = "\n---\n".join([j for j in justs_ods if j])

            row_data = [
                idx,
                item_dict.get("dspace_uuid") or "",
                item_dict.get("doi") or "No registrado",
                item_dict.get("titulo") or "",
                item_dict.get("resumen_original") or "",
                cod_ocde_str,
                nom_ocde_str,
                just_ocde_str,
                num_ods_str,
                nom_ods_str,
                just_ods_str,
                "", # Celda para VRIIC - OCDE
                "", # Celda para VRIIC - ODS
                ""  # Observaciones VRIIC
            ]

            ws.append(row_data)
            current_row = ws.max_row
            fill_actual = fill_par if idx % 2 == 0 else fill_impar

            for c_idx in range(1, len(row_data) + 1):
                cell = ws.cell(row=current_row, column=c_idx)
                cell.font = fuente_datos
                cell.fill = fill_actual
                cell.border = borde_fino
                if c_idx in [1, 2, 3, 6, 9]:
                    cell.alignment = align_center
                else:
                    cell.alignment = align_left

        # Configurar anchos de columna óptimos
        col_widths = {
            1: 6,    # N°
            2: 38,   # UUID
            3: 24,   # DOI
            4: 40,   # Título
            5: 65,   # Resumen
            6: 18,   # Código OCDE
            7: 30,   # Disciplina OCDE
            8: 45,   # Justificación OCDE
            9: 14,   # N° ODS
            10: 28,  # Nombre ODS
            11: 45,  # Justificación ODS
            12: 24,  # Validación OCDE
            13: 24,  # Validación ODS
            14: 30   # Observaciones
        }

        for col_idx, width in col_widths.items():
            ws.column_dimensions[get_column_letter(col_idx)].width = width

        # Verificar si ya existe una planilla idéntica en la ruta destino; si existe, eliminarla antes de recrearla
        file_path = os.path.abspath(output_filename)
        archivo_previo_eliminado = False
        if os.path.exists(file_path):
            if os.path.isfile(file_path):
                os.remove(file_path)
                archivo_previo_eliminado = True
            else:
                raise IsADirectoryError(
                    f"La ruta destino '{file_path}' corresponde a un directorio y no a un archivo."
                )

        parent_dir = os.path.dirname(file_path)
        if parent_dir:
            os.makedirs(parent_dir, exist_ok=True)

        wb.save(file_path)

        return {
            "status": "success",
            "archivo_generado": output_filename,
            "ruta_absoluta": file_path,
            "archivo_previo_eliminado": archivo_previo_eliminado,
            "total_muestra": len(candidatos),
            "clasificados_nuevos": clasificados_nuevos,
            "ya_clasificados_reutilizados": ya_clasificados,
            "mensaje": (
                f"Planilla previa eliminada y muestra de {len(candidatos)} publicaciones regenerada exitosamente en {output_filename}"
                if archivo_previo_eliminado
                else f"Muestra de {len(candidatos)} publicaciones generada y guardada exitosamente en {output_filename}"
            )
        }

    def reset_classifications(
        self,
        db: Session,
        item_id: Optional[int] = None,
        dspace_uuid: Optional[str] = None,
        reset_all: bool = False
    ) -> Dict[str, Any]:
        """
        Elimina las clasificaciones (area_ocde y area_ods) de los registros en dspace_enrichment_queue
        para permitir volver a clasificarlos desde cero.
        - Si se especifica item_id o dspace_uuid: resetea ese ítem en particular.
        - Si reset_all=True: resetea todos los registros que tengan áreas OCDE u ODS asignadas.
        """
        query = db.query(EnrichmentProposal)
        if item_id:
            prop = find_proposal_by_identifier(db, item_id)
            items = [prop] if prop else []
        elif dspace_uuid:
            prop = find_proposal_by_identifier(db, dspace_uuid)
            items = [prop] if prop else []
        elif reset_all:
            items = (
                query.join(ItemCategory)
                .distinct()
                .all()
            )
        else:
            return {
                "status": "error",
                "mensaje": "Debe especificar 'item_id', 'dspace_uuid' o indicar 'reset_all=True' para reiniciar las clasificaciones."
            }

        if not items:
            return {
                "status": "info",
                "total_reseteados": 0,
                "mensaje": "No se encontraron registros con clasificaciones para reiniciar."
            }

        for item in items:
            db.query(FieldProposal).filter(
                FieldProposal.id_proposal == item.id,
                FieldProposal.field_name.in_(["area_ocde", "area_ods"])
            ).delete(synchronize_session=False)
            db.query(ItemCategory).filter(ItemCategory.id_proposal == item.id).delete(synchronize_session=False)
            has_abs = get_field_proposal(item, "dc.description.abstract")
            if has_abs and (has_abs.final_value or has_abs.proposed_value):
                set_proposal_status(db, item, ProposalStatus.EN_REVISION, "Reset_clasificacion")
            else:
                set_proposal_status(db, item, ProposalStatus.DETECTADA, "Reset_clasificacion")
            item.updated_at = datetime.utcnow()

        db.commit()

        return {
            "status": "success",
            "total_reseteados": len(items),
            "mensaje": f"Se eliminaron las clasificaciones de {len(items)} publicación(es) y se restableció su estado."
        }

    async def classify_excel_template(
        self,
        excel_bytes: bytes,
        output_path: Optional[str] = None,
    ) -> bytes:
        """
        Lee una plantilla Excel (como muestra_clasificaciones_vriic.xlsx), extrae título y resumen
        de cada publicación respetando su orden y formato, clasifica áreas OCDE y ODS mediante MS2
        (sin persistir nada en BD: persist=False) y sobrescribe las columnas de clasificación y
        justificación generada por el modelo dentro de la misma plantilla.
        """
        import io
        try:
            import openpyxl
            from openpyxl.styles import Alignment
        except ImportError:
            raise RuntimeError("openpyxl no está instalado en el entorno.")

        wb = openpyxl.load_workbook(io.BytesIO(excel_bytes))
        ws = wb.active
        if ws is None:
            raise ValueError("El archivo Excel no contiene una hoja activa.")

        # Localizar fila de encabezados buscando columnas de Título y Resumen
        header_row_idx = None
        col_map: Dict[str, int] = {}
        for r in range(1, min(20, ws.max_row + 1)):
            row_vals: Dict[str, int] = {}
            for c in range(1, ws.max_column + 1):
                val = ws.cell(row=r, column=c).value
                if val is not None:
                    row_vals[str(val).strip()] = c
            has_title = any("título" in k.lower() or "titulo" in k.lower() for k in row_vals)
            has_abs = any("resumen" in k.lower() or "abstract" in k.lower() for k in row_vals)
            if has_title and has_abs:
                header_row_idx = r
                col_map = row_vals
                break

        if header_row_idx is None:
            raise ValueError("No se encontró la fila de encabezados con Título y Resumen en el Excel.")

        def _find_col(candidates: List[str]) -> Optional[int]:
            for cand in candidates:
                for k, idx in col_map.items():
                    if k.lower() == cand.lower():
                        return idx
            for cand in candidates:
                for k, idx in col_map.items():
                    if cand.lower() in k.lower():
                        return idx
            return None

        col_title = _find_col(["Título de la Publicación", "Título", "Titulo"])
        col_abstract = _find_col(["Resumen (Abstract Original)", "Resumen", "Abstract"])
        col_ocde_code = _find_col(["Código Disciplina OCDE"])
        col_ocde_name = _find_col(["Área / Disciplina OCDE", "Área OCDE"])
        col_ocde_just = _find_col(["Justificación OCDE (Modelo)", "Justificación OCDE"])
        col_ods_code = _find_col(["Código ODS"])
        col_ods_name = _find_col(["Nombre ODS", "Área ODS"])
        col_ods_just = _find_col(["Justificación ODS (Modelo)", "Justificación ODS"])

        if not col_title or not col_abstract:
            raise ValueError("La plantilla Excel debe contener columnas de Título y Resumen.")

        for r in range(header_row_idx + 1, ws.max_row + 1):
            raw_title = ws.cell(row=r, column=col_title).value
            raw_abstract = ws.cell(row=r, column=col_abstract).value
            title_str = str(raw_title).strip() if raw_title is not None else ""
            abstract_str = str(raw_abstract).strip() if raw_abstract is not None else ""
            if not title_str and not abstract_str:
                continue

            res_ms2 = await self.ms2_client.classify(
                item_id=uuid.uuid4(),
                title=title_str or None,
                abstract=abstract_str or None,
                keywords=None,
                persist=False,
            )

            ocde_cats = res_ms2.get("ocde_categories") or []
            ods_cats = res_ms2.get("ods_categories") or []

            ocde_codes = [str(c.get("codigo_disciplina") or c.get("codigo_area") or "").strip() for c in ocde_cats if isinstance(c, dict)]
            ocde_names = [str(c.get("nombre_disciplina") or c.get("nombre_area") or "").strip() for c in ocde_cats if isinstance(c, dict)]
            ocde_justs = [str(c.get("justificacion") or "").strip() for c in ocde_cats if isinstance(c, dict) and str(c.get("justificacion") or "").strip()]
            if not ocde_justs and res_ms2.get("ocde_reasoning"):
                ocde_justs = [str(res_ms2["ocde_reasoning"]).strip()]

            ods_codes = []
            for o in ods_cats:
                if isinstance(o, dict):
                    num = str(o.get("numero_ods") or "").strip()
                    if num:
                        ods_codes.append(num if num.upper().startswith("ODS") else f"ODS {num}")
            ods_names = [str(o.get("nombre_ods") or "").strip() for o in ods_cats if isinstance(o, dict) and str(o.get("nombre_ods") or "").strip()]
            ods_justs = [str(o.get("justificacion") or "").strip() for o in ods_cats if isinstance(o, dict) and str(o.get("justificacion") or "").strip()]
            if not ods_justs and res_ms2.get("ods_reasoning"):
                ods_justs = [str(res_ms2["ods_reasoning"]).strip()]

            updates = [
                (col_ocde_code, "\n".join([x for x in ocde_codes if x])),
                (col_ocde_name, "\n".join([x for x in ocde_names if x])),
                (col_ocde_just, "\n---\n".join(ocde_justs)),
                (col_ods_code, "\n".join(ods_codes)),
                (col_ods_name, "\n".join(ods_names)),
                (col_ods_just, "\n---\n".join(ods_justs)),
            ]
            for c_idx, val in updates:
                if c_idx:
                    cell = ws.cell(row=r, column=c_idx)
                    cell.value = val
                    if cell.alignment is None or not cell.alignment.wrap_text:
                        cell.alignment = Alignment(
                            horizontal=cell.alignment.horizontal if cell.alignment else "left",
                            vertical="top",
                            wrap_text=True,
                        )

        buf = io.BytesIO()
        wb.save(buf)
        out_bytes = buf.getvalue()
        if output_path:
            with open(output_path, "wb") as f_out:
                f_out.write(out_bytes)
        return out_bytes
