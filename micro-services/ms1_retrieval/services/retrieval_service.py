import asyncio
import time
import uuid
from datetime import datetime
from typing import Dict, Any, List, Optional
from sqlalchemy.orm import Session

from models import CandidateMatch, ExternalAPISource, RetrievalResponse, CandidateMetadataDTO
from clients.crossref_client import get_by_doi_crossref, search_crossref
from clients.openalex_client import OpenAlexClient, get_by_doi_openalex
from clients.unpaywall_client import get_metadata_by_doi_unpaywall
from clients.europe_pmc_client import get_by_doi_europe_pmc, search_europe_pmc
from clients.semantic_scholar_client import get_by_doi_semantic_scholar, search_semantic_scholar, get_by_exact_title_semantic_scholar
from services.matching_service import (
    TAU_AUTO,
    TAU_DOI,
    TAU_DUBIOUS,
    calculate_similarity,
    evaluate_doi_match,
    evaluate_no_doi_match,
    normalize_text,
    resolve_multi_source_candidates,
    score_candidate,
)


class MS1RetrievalWorker:
    """
    Lógica de recuperación y validación para MS1.
    Escribe exclusivamente en Candidate_Match y External_API_Source.
    """

    def __init__(self):
        self.openalex_client = OpenAlexClient()

    def _get_external_source(self, db: Session, source_name: str) -> ExternalAPISource:
        src = db.query(ExternalAPISource).filter(ExternalAPISource.name == source_name).first()
        if not src:
            src = ExternalAPISource(name=source_name, base_url="", is_active=True)
            db.add(src)
            db.commit()
            db.refresh(src)
        return src

    def _get_external_source_id(self, db: Session, source_name: str) -> uuid.UUID:
        return self._get_external_source(db, source_name).id

    async def execute_retrieval(
        self,
        item_id: uuid.UUID,
        doi: Optional[str],
        title: Optional[str],
        db: Session,
        excluded_dois: Optional[List[str]] = None,
        excluded_titles: Optional[List[str]] = None,
        excluded_sources: Optional[List[str]] = None,
        alternative_titles: Optional[List[str]] = None,
        author: Optional[str] = None,
        year: Optional[int] = None,
    ) -> Dict[str, Any]:
        results_by_source = {}
        query_statuses = {}
        query_attempts = {}
        match_scores = {}
        scored_candidates: List[Any] = []
        dspace_titles = [t for t in [title, *(alternative_titles or [])] if t and str(t).strip()]

        excluded_dois_set = {str(d).strip().lower() for d in (excluded_dois or []) if d}
        excluded_titles_set = {normalize_text(str(t)) for t in (excluded_titles or []) if t}
        excluded_sources_set = {str(s).strip().lower() for s in (excluded_sources or []) if s}

        def _is_excluded(meta_obj) -> bool:
            if not meta_obj:
                return False
            c_doi = getattr(meta_obj, "doi", None)
            if c_doi and str(c_doi).strip().lower() in excluded_dois_set:
                return True
            c_title = getattr(meta_obj, "title", None)
            if c_title and normalize_text(str(c_title)) in excluded_titles_set:
                return True
            return False

        def _pick_valid_candidate(cand_list: Optional[List[Any]]) -> Any:
            if not cand_list:
                return None
            for cand in cand_list:
                if not _is_excluded(cand):
                    return cand
            return None

        def normalized_doi(value):
            return str(value or "").strip().lower().removeprefix("https://doi.org/").removeprefix("http://doi.org/").removeprefix("doi:").strip()

        has_doi = bool(doi and doi.strip())
        doi_clean = doi.strip() if has_doi else None

        sources = ["Crossref", "OpenAlex", "Unpaywall", "Semantic Scholar", "Europe PMC"]

        for source_name in sources:
            src_obj = self._get_external_source(db, source_name)
            source_id = src_obj.id
            meta = None
            query_result = "sin_datos"
            score = 0.0
            candidate_doi = doi_clean

            if getattr(src_obj, "is_active", True) is False:
                results_by_source[source_name] = None
                query_statuses[source_name] = "deshabilitada"
                match_scores[source_name] = 0.0
                continue

            if source_name.lower() in excluded_sources_set:
                results_by_source[source_name] = None
                query_statuses[source_name] = "excluida"
                match_scores[source_name] = 0.0
                continue

            for attempt in range(1, 4):
                query_attempts[source_name] = attempt
                try:
                    if has_doi:
                        if source_name == "Crossref":
                            meta = await get_by_doi_crossref(doi_clean)
                        elif source_name == "OpenAlex":
                            meta = await get_by_doi_openalex(doi_clean)
                        elif source_name == "Unpaywall":
                            meta = await get_metadata_by_doi_unpaywall(doi_clean)
                        elif source_name == "Semantic Scholar":
                            meta = await get_by_doi_semantic_scholar(doi_clean)
                        elif source_name == "Europe PMC":
                            meta = await get_by_doi_europe_pmc(doi_clean)
                        if _is_excluded(meta):
                            meta = None
                    else:
                        if title:
                            search_limit = 5 if (excluded_dois_set or excluded_titles_set) else 1
                            if source_name == "Crossref":
                                res_list = await search_crossref(title, limit=search_limit)
                                meta = _pick_valid_candidate(res_list)
                            elif source_name == "OpenAlex":
                                candidates = await self.openalex_client.search_candidates_by_title(title, limit=search_limit)
                                if candidates:
                                    meta_list = [c.get("metadata") for c in candidates if c.get("metadata")]
                                    meta = _pick_valid_candidate(meta_list)
                                    candidate_doi = meta.doi if meta else None
                            elif source_name == "Semantic Scholar":
                                # Priorizar coincidencia exacta de título (/paper/search/match)
                                meta = await get_by_exact_title_semantic_scholar(title)
                                if _is_excluded(meta):
                                    meta = None
                                if not meta:
                                    res_list = await search_semantic_scholar(title, limit=search_limit)
                                    meta = _pick_valid_candidate(res_list)
                            elif source_name == "Europe PMC":
                                res_list = await search_europe_pmc(title, limit=search_limit)
                                meta = _pick_valid_candidate(res_list)
    
                    if meta:
                        candidate_doi = meta.doi or candidate_doi
                        if dspace_titles:
                            score, _ = score_candidate(dspace_titles, author, year, meta)
                        else:
                            score = 0.0
                        if has_doi and normalized_doi(meta.doi) and normalized_doi(meta.doi) != normalized_doi(doi_clean):
                            score = 0.0
                            query_result = "descartada"
                        elif not has_doi and score < TAU_DUBIOUS:
                            query_result = "descartada"
                        else:
                            query_result = "exitosa"
                        scored_candidates.append((score, source_name, meta))
                    else:
                        query_result = "sin_datos"
    
                except Exception as e:
                    query_result = "fallida"
                    print(f"[MS1] Error consultando {source_name}")
                if query_result != "fallida":
                    break
                if attempt < 3:
                    await asyncio.sleep(2 ** (attempt - 1))

            raw_json = meta.model_dump() if meta else {"error": query_result}
            cm = CandidateMatch(
                id_proposal=item_id,
                id_external_source=source_id,
                candidate_doi=candidate_doi,
                match_score=score,
                query_result=query_result,
                raw_metadata_json=raw_json,
                retrieved_at=datetime.utcnow()
            )
            db.add(cm)

            # Candidatos descartados (< TAU_DUBIOUS) no se cargan para consolidación en FieldProposal
            results_by_source[source_name] = None if query_result == "descartada" else meta
            query_statuses[source_name] = query_result
            match_scores[source_name] = score

        db.commit()

        if has_doi:
            ranked_general = self._rank_sources(
                results_by_source,
                match_scores,
                preferred_order=["Crossref", "OpenAlex", "Semantic Scholar", "Europe PMC", "Unpaywall"]
            )
            best_source = ranked_general[0] if ranked_general else None
            max_score = match_scores.get(best_source, 0.0) if best_source else 0.0
            if max_score > 0.0 and max_score < TAU_DOI:
                outcome = "COINCIDENCIA_DUDOSA"
            elif max_score >= TAU_DOI:
                outcome = "ALTA_COINCIDENCIA"
            else:
                outcome = "SIN_DATOS"
            # Each contributor must independently meet the DOI threshold. For a doubtful
            # match, show only the best candidate for human review; never mix articles.
            if outcome == "ALTA_COINCIDENCIA":
                cluster_results = {src: meta for src, meta in results_by_source.items()
                                   if meta and match_scores.get(src, 0) >= TAU_DOI}
            elif outcome == "COINCIDENCIA_DUDOSA":
                cluster_results = {best_source: results_by_source[best_source]}
            else:
                cluster_results = {}
        else:
            outcome, winning_cluster, max_score = resolve_multi_source_candidates(
                scored_candidates,
                tau_auto=TAU_AUTO,
                tau_dubious=TAU_DUBIOUS,
            )
            cluster_results = {src: cand for _, src, cand in winning_cluster}
            if winning_cluster:
                ranked_cluster = self._rank_sources(
                    cluster_results,
                    match_scores,
                    preferred_order=["Crossref", "OpenAlex", "Semantic Scholar", "Europe PMC", "Unpaywall"],
                )
                best_source = ranked_cluster[0] if ranked_cluster else winning_cluster[0][1]
            else:
                best_source = None

        if query_statuses and all(status in ("fallida", "deshabilitada", "excluida") for status in query_statuses.values()) and "fallida" in query_statuses.values():
            outcome = "ERROR"
        consolidated = self._consolidate(cluster_results, doi_clean, match_scores) if cluster_results else {}

        return {
            "outcome": outcome,
            "max_score": max_score,
            "best_source": best_source,
            "consolidated": consolidated,
            "query_statuses": query_statuses,
            "query_attempts": query_attempts
        }

    def _rank_sources(
        self,
        results_by_source: Dict[str, Any],
        match_scores: Optional[Dict[str, float]] = None,
        preferred_order: Optional[List[str]] = None
    ) -> List[str]:
        """
        Ordena las fuentes disponibles según:
        1. Intervalo de confianza (match_score descendente).
        2. En caso de empate o puntajes prácticamente idénticos dentro del redondeo a 2 decimales,
           se utiliza el orden de prioridad académica como criterio de desempate.
        3. Si existe una fuente de confianza alta o moderada (>= 0.70), descarta fuentes con score < 0.60
           para evitar contaminación de metadatos con artículos no coincidentes.
        """
        if preferred_order is None:
            preferred_order = ["Crossref", "OpenAlex", "Semantic Scholar", "Europe PMC", "Unpaywall"]

        scores = match_scores or {}

        valid_sources = [s for s in preferred_order if results_by_source.get(s)]
        for s in results_by_source:
            if results_by_source.get(s) and s not in valid_sources:
                valid_sources.append(s)

        if not valid_sources:
            return []

        max_score = max((scores.get(s, 0.0) for s in valid_sources), default=0.0)
        if max_score >= 0.70:
            filtered = [s for s in valid_sources if scores.get(s, 0.0) >= 0.60]
            if filtered:
                valid_sources = filtered

        def sort_key(s: str):
            score = scores.get(s, 0.0)
            pref_idx = preferred_order.index(s) if s in preferred_order else 999
            return (-round(score, 2), pref_idx)

        return sorted(valid_sources, key=sort_key)

    def _consolidate(
        self,
        results_by_source: Dict[str, Any],
        best_doi: Optional[str],
        match_scores: Optional[Dict[str, float]] = None
    ) -> Dict[str, Any]:
        scores = match_scores or {}

        # Abstract: priorizar fuente con mayor confianza, desempate académico
        abstract = None
        abstract_source = None
        ranked_abstract_sources = self._rank_sources(
            results_by_source,
            scores,
            preferred_order=["Crossref", "OpenAlex", "Semantic Scholar", "Europe PMC"]
        )
        for s in ranked_abstract_sources:
            meta = results_by_source.get(s)
            if meta and getattr(meta, "abstract", None) and len(meta.abstract.strip()) > 20:
                abstract = meta.abstract.strip()
                abstract_source = s
                break

        # Palabras clave del autor (filtrando fuentes descartadas por bajo score)
        author_kws = set()
        keyword_sources = {}
        ranked_kws_sources = self._rank_sources(
            results_by_source,
            scores,
            preferred_order=["Crossref", "OpenAlex", "Semantic Scholar", "Europe PMC"]
        )
        for s in ranked_kws_sources:
            meta = results_by_source.get(s)
            if meta:
                kws = getattr(meta, "author_keywords", None) or getattr(meta, "keywords", None) or []
                for k in kws:
                    if k and len(k.strip()) > 2:
                        author_kws.add(k.strip())
                        keyword_sources.setdefault(k.strip(), []).append(s)

        # Conceptos automáticos algorítmicos (OpenAlex, sólo si tiene confianza suficiente)
        automated_concepts = set()
        ranked_openalex = self._rank_sources(
            results_by_source,
            scores,
            preferred_order=["OpenAlex"]
        )
        if "OpenAlex" in ranked_openalex:
            openalex_meta = results_by_source.get("OpenAlex")
            if openalex_meta and getattr(openalex_meta, "automated_concepts", None):
                for c in openalex_meta.automated_concepts:
                    if c:
                        automated_concepts.add(c.strip())

        # Financiamiento desglosado: unión deduplicada entre Crossref, OpenAlex y Europe PMC
        funding_agency = None
        funding_id = None
        funding_grant = None
        funders_list = []
        seen_funders = set()
        ranked_funding_sources = self._rank_sources(
            results_by_source,
            scores,
            preferred_order=["Crossref", "OpenAlex", "Europe PMC"]
        )
        for s in ranked_funding_sources:
            meta = results_by_source.get(s)
            if not meta:
                continue
            src_funders = list(getattr(meta, "funders", None) or [])
            if not src_funders and getattr(meta, "funding_agency", None):
                src_funders = [{
                    "agency": getattr(meta, "funding_agency", None),
                    "funding_id": getattr(meta, "funding_id", None),
                    "grant_number": getattr(meta, "funding_grant_number", None),
                }]
            for f in src_funders:
                if not isinstance(f, dict):
                    continue
                ag = (f.get("agency") or "").strip()
                if not ag:
                    continue
                gr = (f.get("grant_number") or "").strip() or None
                fid = (f.get("funding_id") or "").strip() or None
                key = (ag.lower(), (gr or "").lower())
                if key not in seen_funders:
                    seen_funders.add(key)
                    funders_list.append({
                        "agency": ag,
                        "funding_id": fid,
                        "grant_number": gr,
                        "source": s,
                    })
                    if funding_agency is None:
                        funding_agency = ag
                        funding_id = fid
                        funding_grant = gr

        # Acceso abierto, Licencia y Versión
        oa_status = None
        license_val = None
        version_type = None
        oa_source = license_source = version_source = None
        ranked_oa_sources = self._rank_sources(
            results_by_source,
            scores,
            preferred_order=["Unpaywall", "OpenAlex", "Crossref", "Europe PMC"]
        )
        for s in ranked_oa_sources:
            meta = results_by_source.get(s)
            if meta and (getattr(meta, "oa_status", None) or getattr(meta, "license", None) or getattr(meta, "version_type", None)):
                if not oa_status and getattr(meta, "oa_status", None):
                    oa_status, oa_source = meta.oa_status, s
                if not license_val and getattr(meta, "license", None):
                    license_val, license_source = meta.license, s
                if not version_type and getattr(meta, "version_type", None):
                    version_type, version_source = meta.version_type, s

        # DOI: si no se proporcionó uno original, se prioriza el DOI de la fuente con mayor match_score
        final_doi = best_doi
        if not final_doi:
            ranked_doi_sources = self._rank_sources(
                results_by_source,
                scores,
                preferred_order=["Crossref", "OpenAlex", "Semantic Scholar", "Europe PMC"]
            )
            for s in ranked_doi_sources:
                meta = results_by_source.get(s)
                if meta and getattr(meta, "doi", None):
                    final_doi = meta.doi
                    break

        return {
            "doi": final_doi,
            "abstract": abstract,
            "abstract_source": abstract_source,
            "keyword_sources": keyword_sources,
            "sources": [s for s, meta in results_by_source.items() if meta],
            "oa_source": oa_source, "license_source": license_source, "version_source": version_source,
            "author_keywords": ", ".join(sorted(author_kws)) if author_kws else None,
            "automated_concepts": ", ".join(sorted(automated_concepts)) if automated_concepts else None,
            "funding_agency": funding_agency,
            "funding_id": funding_id,
            "funding_grant_number": funding_grant,
            "funders": funders_list,
            "oa_status": oa_status,
            "license": license_val,
            "version_type": version_type
        }

