import os
import sys
import uuid
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from tests.test_utils import import_service_module

MetadataResponse = import_service_module("ms1_retrieval", "models.metadata_model").MetadataResponse
_ret_mod = import_service_module("ms1_retrieval", "services.retrieval_service")
MS1RetrievalWorker = _ret_mod.MS1RetrievalWorker


class TestRejectionExclusion(unittest.IsolatedAsyncioTestCase):
    async def test_execute_retrieval_skips_excluded_doi_and_title(self):
        worker = MS1RetrievalWorker()
        mock_db = MagicMock()
        mock_src = MagicMock()
        mock_src.id = uuid.uuid4()
        mock_db.query.return_value.filter.return_value.first.return_value = mock_src

        wrong_candidate = MetadataResponse(
            title="Wrong Paper Homonym",
            doi="10.1000/wrong",
            source="crossref",
            abstract="Wrong abstract that was rejected"
        )
        right_candidate = MetadataResponse(
            title="Actual Target Publication",
            doi="10.1000/right",
            source="crossref",
            abstract="Correct abstract from second candidate"
        )

        with patch.object(_ret_mod, "search_crossref", new=AsyncMock(return_value=[wrong_candidate, right_candidate])), \
             patch.object(worker.openalex_client, "search_candidates_by_title", new=AsyncMock(return_value=[])), \
             patch.object(_ret_mod, "get_by_exact_title_semantic_scholar", new=AsyncMock(return_value=None)), \
             patch.object(_ret_mod, "search_semantic_scholar", new=AsyncMock(return_value=[])), \
             patch.object(_ret_mod, "search_europe_pmc", new=AsyncMock(return_value=[])):

            res = await worker.execute_retrieval(
                item_id=uuid.uuid4(),
                doi=None,
                title="Actual Target Publication",
                db=mock_db,
                excluded_dois=["10.1000/wrong"],
                excluded_titles=["Wrong Paper Homonym"]
            )

        self.assertEqual(res["consolidated"]["doi"], "10.1000/right")
        self.assertEqual(res["consolidated"]["abstract"], "Correct abstract from second candidate")
        self.assertGreaterEqual(res["max_score"], 0.95)


if __name__ == "__main__":
    unittest.main()

