import asyncio
import os
import sys
import unittest
import uuid
from unittest.mock import AsyncMock, patch
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from tests.test_utils import create_sqlite_test_engine, import_service_module

_ms1_models = import_service_module("ms1_retrieval", "models")
Base = import_service_module("ms1_retrieval", "common.database").Base
CandidateMatch = _ms1_models.CandidateMatch
MetadataResponse = import_service_module("ms1_retrieval", "models.metadata_model").MetadataResponse
matching = import_service_module("ms1_retrieval", "services.matching_service")
retrieval_mod = import_service_module("ms1_retrieval", "services.retrieval_service")
MS1RetrievalWorker = retrieval_mod.MS1RetrievalWorker


class TestObservacion5Matching(unittest.TestCase):
    def setUp(self):
        self.engine = create_sqlite_test_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        Base.metadata.create_all(bind=self.engine)
        self.db = SessionLocal()
        self.worker = MS1RetrievalWorker()

    def tearDown(self):
        self.db.close()

    def test_fin_doi_consolidation_rejects_mismatched_source(self):
        title = "Machine learning for renewable energy forecasting"
        good = MetadataResponse(title=title, doi="10.1000/good", source="crossref",
                                author_keywords=["renewable energy"])
        wrong = MetadataResponse(title=title, doi="10.1000/other", source="openalex",
                                 author_keywords=["contamination"], funders=[{"agency": "Wrong"}])
        weak = MetadataResponse(title="marine biology in the pacific ocean", doi="10.1000/good",
                                source="unpaywall", oa_status="closed")
        with patch.object(retrieval_mod, "get_by_doi_crossref", new=AsyncMock(return_value=good)), \
             patch.object(retrieval_mod, "get_by_doi_openalex", new=AsyncMock(return_value=wrong)), \
             patch.object(retrieval_mod, "get_metadata_by_doi_unpaywall", new=AsyncMock(return_value=weak)), \
             patch.object(retrieval_mod, "get_by_doi_semantic_scholar", new=AsyncMock(return_value=None)), \
             patch.object(retrieval_mod, "get_by_doi_europe_pmc", new=AsyncMock(return_value=None)):
            res = asyncio.run(self.worker.execute_retrieval(uuid.uuid4(), "10.1000/good", title, self.db))
        self.assertEqual(res["outcome"], "ALTA_COINCIDENCIA")
        self.assertEqual(res["consolidated"]["keyword_sources"], {"renewable energy": ["Crossref"]})
        self.assertFalse(res["consolidated"]["funders"])
        self.assertIsNone(res["consolidated"]["oa_status"])

    def test_token_matching_bilingual_author_year_and_veto(self):
        # Título en español + alternativo en inglés + inversión sintáctica + subtítulo extra
        cand_en = MetadataResponse(
            title="Artificial Intelligence Applications in Institutional Repositories: A Systematic Review",
            authors=["Juan Pérez", "María Gómez"],
            year=2023,
            source="crossref",
        )
        score, parts = matching.score_candidate(
            dspace_titles=[
                "Aplicaciones de la Inteligencia Artificial en Repositorios Institucionales",
                "Applications of Artificial Intelligence in Institutional Repositories",
            ],
            dspace_first_author="Pérez, Juan",
            dspace_year=2022,  # ±1 año (Online First) -> s_year = 0.7
            candidate=cand_en,
        )
        self.assertGreaterEqual(parts["s_title"], 0.90)
        self.assertEqual(parts["s_author"], 1.0)
        self.assertEqual(parts["s_year"], 0.7)
        self.assertGreater(score, 0.90)

        # Veto mínimo de título (< 0.50) aunque coincida el mismo autor y el mismo año
        cand_other = MetadataResponse(
            title="Quantum Cryptography in Satellite Networks",
            authors=["Juan Pérez"],
            year=2022,
            source="openalex",
        )
        veto_score, veto_parts = matching.score_candidate(
            dspace_titles=["Aplicaciones de la Inteligencia Artificial en Repositorios"],
            dspace_first_author="Pérez, Juan",
            dspace_year=2022,
            candidate=cand_other,
        )
        self.assertEqual(veto_score, 0.0)
        self.assertLess(veto_parts["s_title"], 0.50)

    def test_clustering_and_ambiguity_detection(self):
        # Dos fuentes equivalentes (mismo DOI/título) vs un segundo clúster muy cercano (< 0.05)
        c1_cr = MetadataResponse(
            title="Machine Learning for Clinical Triage in Emergency Care",
            authors=["Smith, John"],
            year=2021,
            doi="10.1000/a1",
            source="crossref",
        )
        c1_oa = MetadataResponse(
            title="Machine Learning for Clinical Triage in Emergency Care",
            authors=["John Smith"],
            year=2021,
            doi="10.1000/a1",
            source="openalex",
        )
        c2_other = MetadataResponse(
            title="Machine Learning for Clinical Triage in Primary Care",
            authors=["Smith, John"],
            year=2021,
            doi="10.1000/b2",
            source="semanticscholar",
        )
        outcome, cluster, _ = matching.resolve_multi_source_candidates(
            [(0.98, "Crossref", c1_cr), (0.98, "OpenAlex", c1_oa), (0.95, "Semantic Scholar", c2_other)],
            tau_auto=0.95,
            tau_dubious=0.70,
        )
        self.assertEqual(outcome, "COINCIDENCIA_DUDOSA")
        self.assertEqual(len(cluster), 2)

    def test_discarded_candidates_and_deduplicated_funding_union(self):
        prop_id = uuid.uuid4()
        low_meta = MetadataResponse(
            title="Unrelated Topic on Marine Biology",
            authors=["Other Author"],
            year=2010,
            source="crossref",
            abstract="This should not enter FieldProposal",
        )

        with patch.object(retrieval_mod, "search_crossref", new=AsyncMock(return_value=[low_meta])), \
             patch.object(self.worker.openalex_client, "search_candidates_by_title", new=AsyncMock(return_value=[])), \
             patch.object(retrieval_mod, "get_by_exact_title_semantic_scholar", new=AsyncMock(return_value=None)), \
             patch.object(retrieval_mod, "search_semantic_scholar", new=AsyncMock(return_value=[])), \
             patch.object(retrieval_mod, "search_europe_pmc", new=AsyncMock(return_value=[])):
            res = asyncio.run(self.worker.execute_retrieval(
                item_id=prop_id,
                doi=None,
                title="Deep Learning for Renewable Energy Forecasting",
                db=self.db,
            ))

        self.assertEqual(res["outcome"], "SIN_DATOS")
        self.assertEqual(res["consolidated"], {})
        self.assertEqual(res["query_statuses"]["Crossref"], "descartada")
        cm = self.db.query(CandidateMatch).filter(CandidateMatch.id_proposal == prop_id).first()
        self.assertEqual(cm.query_result, "descartada")

        # Unión deduplicada de financiamiento entre Crossref y OpenAlex
        consolidated = self.worker._consolidate(
            {
                "Crossref": MetadataResponse(
                    title="T",
                    source="crossref",
                    funders=[{"agency": "ANID", "grant_number": "123"}],
                ),
                "OpenAlex": MetadataResponse(
                    title="T",
                    source="openalex",
                    funders=[
                        {"agency": "ANID", "grant_number": "123"},
                        {"agency": "CORFO", "grant_number": "456"},
                    ],
                ),
            },
            best_doi=None,
            match_scores={"Crossref": 0.98, "OpenAlex": 0.97},
        )
        agencies = [f["agency"] for f in consolidated["funders"]]
        self.assertEqual(agencies, ["ANID", "CORFO"])

    def test_portuguese_stopwords_diacritics_and_bilingual_alternative(self):
        # Stop words en portugués ("da", "no", "pela", "em", "dos") + diacríticos (ç, ã, ô)
        toks = matching.tokenize("Avaliação da Qualidade do Ar no Transporte Público em São Paulo")
        self.assertNotIn("da", toks)
        self.assertNotIn("do", toks)
        self.assertNotIn("no", toks)
        self.assertNotIn("em", toks)
        self.assertIn("avaliacao", toks)
        self.assertIn("sao", toks)

        cand_pt = MetadataResponse(
            title="Avaliacao da qualidade do ar no transporte publico em Sao Paulo: estudo de caso",
            authors=["Silva, Maria"],
            year=2023,
            source="openalex",
        )
        score, parts = matching.score_candidate(
            dspace_titles=["Avaliação da qualidade do ar no transporte público em São Paulo"],
            dspace_first_author="Maria Silva",
            dspace_year=2023,
            candidate=cand_pt,
        )
        self.assertGreaterEqual(parts["s_title"], 0.90)
        self.assertGreaterEqual(score, 0.95)


if __name__ == "__main__":
    unittest.main()
