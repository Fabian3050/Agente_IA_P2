import os
import sys
import unittest
from unittest.mock import AsyncMock, patch, MagicMock
import httpx

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from tests.test_utils import import_service_module

_s2_client = import_service_module("ms1_retrieval", "clients.semantic_scholar_client")
get_by_exact_title_semantic_scholar = _s2_client.get_by_exact_title_semantic_scholar
search_semantic_scholar = _s2_client.search_semantic_scholar
_parse_semantic_scholar_item = _s2_client._parse_semantic_scholar_item
MetadataResponse = import_service_module("ms1_retrieval", "models.metadata_model").MetadataResponse


class TestSemanticScholarExactTitle(unittest.IsolatedAsyncioTestCase):

    async def test_get_by_exact_title_semantic_scholar_match_success(self):
        """
        Verifica que el nuevo método consulte /paper/search/match y parsee
        correctamente los metadatos completos devueltos por Semantic Scholar.
        """
        mock_response_data = {
            "paperId": "abcdef1234567890",
            "matchScore": 142.5,
            "title": "Attention Is All You Need",
            "year": 2017,
            "authors": [
                {"authorId": "1", "name": "Ashish Vaswani"},
                {"authorId": "2", "name": "Noam Shazeer"}
            ],
            "externalIds": {
                "DOI": "10.48550/arXiv.1706.03762",
                "ArXiv": "1706.03762"
            },
            "url": "https://www.semanticscholar.org/paper/abcdef1234567890",
            "abstract": "The dominant sequence transduction models are based on complex recurrent or convolutional neural networks...",
            "s2FieldsOfStudy": [
                {"category": "Computer Science", "source": "s2-fos-model"}
            ],
            "openAccessPdf": {
                "url": "https://arxiv.org/pdf/1706.03762.pdf",
                "status": "GOLD"
            }
        }

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = mock_response_data

        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = mock_resp
            result = await get_by_exact_title_semantic_scholar("Attention Is All You Need")

            self.assertIsNotNone(result)
            self.assertEqual(result.title, "Attention Is All You Need")
            self.assertEqual(result.doi, "10.48550/arXiv.1706.03762")
            self.assertEqual(result.year, 2017)
            self.assertEqual(result.source, "semanticscholar")
            self.assertIn("Ashish Vaswani", result.authors)
            self.assertTrue(result.abstract.startswith("The dominant sequence"))
            self.assertIsNone(result.author_keywords)
            self.assertEqual(result.automated_concepts, ["Computer Science"])
            self.assertEqual(result.oa_status, "GOLD")

            # Verifica que la URL llamada sea exactamente /paper/search/match
            args, kwargs = mock_get.call_args
            self.assertEqual(args[0], "https://api.semanticscholar.org/graph/v1/paper/search/match")
            self.assertEqual(kwargs["params"]["query"], "Attention Is All You Need")

    async def test_get_by_exact_title_semantic_scholar_fallback_to_paper_title(self):
        """
        Verifica que si /paper/search/match responde 404, el cliente intente
        el fallback secundario /paper/title:{title}.
        """
        mock_404_resp = MagicMock()
        mock_404_resp.status_code = 404

        mock_200_resp = MagicMock()
        mock_200_resp.status_code = 200
        mock_200_resp.json.return_value = {
            "title": "Deep Learning for Visual Understanding",
            "year": 2020,
            "authors": [{"name": "Y. LeCun"}],
            "externalIds": {"DOI": "10.1000/182"},
            "abstract": "A review of modern deep learning methodologies.",
            "s2FieldsOfStudy": []
        }

        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            mock_get.side_effect = [mock_404_resp, mock_200_resp]
            result = await get_by_exact_title_semantic_scholar("Deep Learning for Visual Understanding")

            self.assertIsNotNone(result)
            self.assertEqual(result.title, "Deep Learning for Visual Understanding")
            self.assertEqual(result.doi, "10.1000/182")
            self.assertEqual(mock_get.call_count, 2)

    async def test_get_by_exact_title_semantic_scholar_empty_or_short(self):
        """Verifica que títulos vacíos o demasiado cortos (< 4 caracteres) no llamen a la API."""
        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            r1 = await get_by_exact_title_semantic_scholar("")
            r2 = await get_by_exact_title_semantic_scholar("   ")
            r3 = await get_by_exact_title_semantic_scholar("AI")
            self.assertIsNone(r1)
            self.assertIsNone(r2)
            self.assertIsNone(r3)
            mock_get.assert_not_called()

    async def test_retrieval_worker_invokes_exact_title_semantic_scholar(self):
        """
        Verifica que MS1RetrievalWorker priorice get_by_exact_title_semantic_scholar
        al consultar Semantic Scholar por título.
        """
        _ret_mod = import_service_module("ms1_retrieval", "services.retrieval_service")
        MS1RetrievalWorker = _ret_mod.MS1RetrievalWorker

        worker = MS1RetrievalWorker()
        mock_db = MagicMock()

        mock_meta = MetadataResponse(
            title="Solar Energy Cell Materials",
            authors=["Dr. Solar"],
            doi="10.1016/solar.2023",
            source="semanticscholar",
            abstract="High efficiency solar cells...",
            automated_concepts=["Renewable Energy"]
        )

        with patch.object(_ret_mod, "get_by_exact_title_semantic_scholar", new_callable=AsyncMock) as mock_exact:
            mock_exact.return_value = mock_meta
            import uuid
            with patch.object(worker, "_get_external_source_id", return_value=uuid.uuid4()):
                res = await worker.execute_retrieval(
                    item_id="00000000-0000-0000-0000-000000000001",
                    doi=None,
                    title="Solar Energy Cell Materials",
                    db=mock_db
                )

            mock_exact.assert_called_once_with("Solar Energy Cell Materials")
            self.assertEqual(res["outcome"], "ALTA_COINCIDENCIA")
            self.assertEqual(res["query_statuses"]["Semantic Scholar"], "exitosa")
            self.assertEqual(res["best_source"], "Semantic Scholar")

    async def test_enrichment_service_queue_enrichment_via_exact_semantic_scholar(self):
        """
        Verifica que al enriquecer una propuesta EnrichmentProposal que carece de abstract,
        la coincidencia exacta de título en Semantic Scholar recupere abstract, DOI y concepts.
        """
        import uuid
        _ms4_models = import_service_module("ms4_orchestrator", "models")
        DSpaceItem = _ms4_models.DSpaceItem
        EnrichmentProposal = _ms4_models.EnrichmentProposal
        Status = _ms4_models.Status
        ProposalStatus = _ms4_models.ProposalStatus
        EnrichmentService = import_service_module("ms4_orchestrator", "services.enrichment_service").EnrichmentService
        create_sqlite_test_engine = import_service_module("ms4_orchestrator", "common.database")
        from tests.test_utils import create_sqlite_test_engine as _mk_engine
        from sqlalchemy.orm import sessionmaker

        engine = _mk_engine("sqlite:///:memory:")
        Session = sessionmaker(bind=engine)
        Status.metadata.create_all(bind=engine, tables=[t for t in Status.metadata.sorted_tables if t.schema == "ms4_orchestrator"])
        db = Session()
        st_det = Status(name=ProposalStatus.DETECTADA, is_terminal=False)
        db.add(st_det)
        db.flush()

        ds_item = DSpaceItem(uuid_dspace="uuid-ss-101", title="Quantum Computing Advancements in 2024")
        db.add(ds_item)
        db.flush()
        prop = EnrichmentProposal(id_dspace_item=ds_item.id, id_status=st_det.id, proposal_number=1, is_active=True)
        db.add(prop)
        db.commit()

        service = EnrichmentService()

        mock_ss_resp = MagicMock()
        mock_ss_resp.status_code = 200
        mock_ss_resp.json.return_value = {
            "title": "Quantum Computing Advancements in 2024",
            "externalIds": {"DOI": "10.1103/quantum.2024"},
            "abstract": "Quantum computing has demonstrated groundbreaking computational speedups...",
            "s2FieldsOfStudy": [{"category": "Quantum Physics"}, {"category": "Algorithms"}],
        }

        with patch.object(service.ms1_client, "retrieve", new_callable=AsyncMock) as mock_ms1, \
             patch("httpx.AsyncClient.get", new_callable=AsyncMock, return_value=mock_ss_resp), \
             patch.object(service.ms2_client, "classify", new_callable=AsyncMock) as mock_ms2:
            mock_ms1.return_value = {"outcome": "ALTA_COINCIDENCIA", "best_source": "Semantic Scholar", "max_score": 0.98,
                "consolidated": {"abstract": mock_ss_resp.json.return_value["abstract"],
                                 "abstract_source": "Semantic Scholar", "doi": "10.1103/quantum.2024",
                                 "author_keywords": ["Quantum Physics", "Algorithms"]}}
            mock_ms2.return_value = {
                "area_ocde": ["1.03 Ciencias Físicas"],
                "area_ods": ["9 Industria, Innovación e Infraestructura"]
            }
            result = await service.enrich_item(prop, db, classify_with_ai=True)

        self.assertIn(result["estado"], ["ENRIQUECIDO", "ENRIQUECIDO_FUENTES", "COMPLETO"])
        self.assertEqual(result["abstract_enriquecido"], "Quantum computing has demonstrated groundbreaking computational speedups...")
        self.assertEqual(result["doi"], "10.1103/quantum.2024")
        self.assertIn("Quantum Physics", result["palabras_clave"])
        self.assertIn("Semantic Scholar", result["fuente_enriquecimiento"])
        db.close()

    async def test_rate_limiter_retries_on_429(self):
        _rl_mod = import_service_module("ms1_retrieval", "clients.rate_limiter")
        limiter = _rl_mod.ProviderRateLimiter({"semanticscholar": 0.01})
        resp_429 = MagicMock(status_code=429, headers={"Retry-After": "0.01"})
        resp_200 = MagicMock(status_code=200, headers={})
        mock_client = MagicMock()
        mock_client.get = AsyncMock(side_effect=[resp_429, resp_200])

        res = await limiter.get(mock_client, "https://example.org", provider="semanticscholar", max_retries=1)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(mock_client.get.await_count, 2)


if __name__ == "__main__":
    unittest.main()
