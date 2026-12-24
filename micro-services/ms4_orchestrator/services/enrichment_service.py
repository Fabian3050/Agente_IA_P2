import asyncio
import os
import uuid
from sqlalchemy import func, and_, case
from datetime import datetime
from typing import Optional, List, Dict, Any
from sqlalchemy.orm import Session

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

    async def enrich_item(self, item: EnrichmentProposal, db: Session, classify_with_ai: bool = True, actor_id=None) -> Dict[str, Any]:
        from services.orchestrator_service import MS4Orchestrator
        orch = MS4Orchestrator()
        orch.ms1, orch.ms2 = self.ms1_client, self.ms2_client
        result = await orch.run_pipeline_for_item(db, item, classify_with_ai, actor_id)
        db.refresh(item)
        view = proposal_to_queue_dict(item)
        return {**view, **result, "tiene_abstract": bool(view.get("abstract_enriquecido") or view.get("resumen_original"))}

    async def enrich_item_by_id(self, item_id: Any, db: Session, classify_with_ai: bool = True, actor_id=None) -> Optional[Dict[str, Any]]:
        item = find_proposal_by_identifier(db, item_id)
        if not item:
            return None
        return await self.enrich_item(item, db, classify_with_ai=classify_with_ai, actor_id=actor_id)

    async def enrich_item_by_uuid(self, dspace_uuid: str, db: Session, classify_with_ai: bool = True, actor_id=None) -> Optional[Dict[str, Any]]:
        item = find_proposal_by_identifier(db, dspace_uuid)
        if not item:
            return None
        return await self.enrich_item(item, db, classify_with_ai=classify_with_ai, actor_id=actor_id)

    async def enrich_batch(self, limit: int = 5, estado_filtro: str = "PENDIENTE", classify_with_ai: bool = True, db: Session = None) -> Dict[str, Any]:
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

    # Legacy experimental operations intentionally retired. The isolated Excel
    # workflow below never writes classification or proposal history.
    async def generate_vriic_sample(self, *args, **kwargs):
        raise ValueError("Use classify_excel_template (evaluación sin persistencia).")

    def reset_classifications(self, *args, **kwargs):
        raise ValueError("El borrado masivo de clasificaciones está deshabilitado.")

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
