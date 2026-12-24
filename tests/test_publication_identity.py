"""Pruebas aisladas de identificación institucional SEG-05."""
import importlib.util
import unittest
import sys
import types
from unittest.mock import AsyncMock, MagicMock, patch
import httpx
import uuid
from pathlib import Path

# Cargar sin cambiar el contexto de módulos de los demás microservicios.
spec = importlib.util.spec_from_file_location(
    "publication_identity_test_subject",
    Path(__file__).resolve().parents[1] / "micro-services" / "ms4_orchestrator"
    / "services" / "publication_identity.py",
)
identity = importlib.util.module_from_spec(spec)
spec.loader.exec_module(identity)
academic_identities = identity.academic_identities
build_person_orcid_map = identity.build_person_orcid_map
extract_author_identities = identity.extract_author_identities
extract_person_orcid = identity.extract_person_orcid
matches_academic_authorship = identity.matches_academic_authorship
normalize_orcid = identity.normalize_orcid
normalize_person_id = identity.normalize_person_id


A = "0000-0002-1825-0097"
B = "0000-0001-5109-3700"
X = "0000-0002-1694-233X"


class TestPublicationIdentity(unittest.TestCase):
    def test_valid_orcid_formats(self):
        for raw in (A, "https://orcid.org/" + A, "http://orcid.org/" + A, " " + A + " "):
            with self.subTest(raw=raw):
                self.assertEqual(normalize_orcid(raw), A)
        self.assertEqual(normalize_orcid(X.lower()), X)

    def test_invalid_orcid_formats_and_checksum(self):
        for raw in (None, 123, {}, [], "", "%", "_", "0000-0002-1825-0098",
                    A + "9", "ORCID:" + A, "https://other.example/" + A,
                    "https://orcid.org/" + A + "?test=1", A + " " + B):
            with self.subTest(raw=raw):
                self.assertIsNone(normalize_orcid(raw))

    def test_author_field_exact_values_and_multiple_authors(self):
        metadata = {"dc.contributor.author.orcid": [{"value": A}, {"value": "https://orcid.org/" + B}]}
        self.assertEqual(extract_author_identities(metadata), {("orcid", A), ("orcid", B)})
        self.assertTrue(matches_academic_authorship({"orcid": A}, metadata))
        self.assertTrue(matches_academic_authorship({"orcid": B}, metadata))
        self.assertFalse(matches_academic_authorship({"orcid": X}, metadata))

    def test_other_metadata_fields_do_not_authorize(self):
        for field in ("dc.title", "dc.description.abstract", "dc.identifier.doi",
                      "dc.identifier.orcid", "dc.contributor.editor", "dc.contributor.funder",
                      "person.identifier.orcid", "metadatos_recuperados"):
            self.assertFalse(matches_academic_authorship({"orcid": A}, {field: [{"value": A}]}))

    def test_no_substring_match_or_fallback_to_value(self):
        for metadata in (
            {"dc.contributor.author.orcid": [{"value": "Other researcher " + A}]},
            {"dc.contributor.author": [{"value": A, "authority": None}]},
            {"dc.contributor.author": [{"value": "Name", "authority": A+"extra"}]},
            {"dc.contributor.author.orcid": [{"value": A + B}]},
        ):
            self.assertFalse(matches_academic_authorship({"orcid": A}, metadata))

    def test_controlled_author_authority(self):
        person = str(uuid.uuid4())
        metadata = {"dc.contributor.author": [
            {"value": "Researcher", "authority": person, "confidence": 600},
            {"value": "Other", "authority": A, "confidence": 600},
            {"value": "Third", "authority": "will be referenced::ORCID::" + B, "confidence": 600},
        ]}
        self.assertEqual(extract_author_identities(metadata), {
            ("person", person), ("orcid", A), ("orcid", B),
        })
        self.assertTrue(matches_academic_authorship({"orcid": A}, metadata))

    def test_tentative_authority_rejected(self):
        for confidence in (-1, 0, 400, "600", True):
            self.assertEqual(extract_author_identities({"dc.contributor.author": [
                {"value": "Name", "authority": A, "confidence": confidence},
            ]}), set())

    def test_person_orcid_requires_exact_single_identity(self):
        self.assertEqual(extract_person_orcid({"person.identifier.orcid": [{"value": A}]}), A)
        self.assertEqual(extract_person_orcid({"person.identifier.orcid": [{"value": A}, {"value": A}]}), A)
        self.assertIsNone(extract_person_orcid({"person.identifier.orcid": [{"value": A}, {"value": B}]}))
        self.assertIsNone(extract_person_orcid({"person.identifier.orcid": [{"value": A}, {"value": "invalid"}]}))
        self.assertIsNone(extract_person_orcid({"dc.description.abstract": [{"value": A}]}))

    def test_ambiguous_person_orcid_mapping_omitted(self):
        person_a, person_b, person_c = [str(uuid.uuid4()) for _ in range(3)]
        self.assertEqual(build_person_orcid_map({person_a: A, person_b: A, person_c: B}), {person_c: B})

    def test_person_claim_alone_does_not_grant_access(self):
        person = str(uuid.uuid4())
        metadata = {"dc.contributor.author": [{"value": "Name", "authority": person, "confidence": 600}]}
        self.assertEqual(academic_identities({"dspace_person_id": person}), set())
        self.assertFalse(matches_academic_authorship({"orcid": A, "dspace_person_id": person}, metadata))

    def test_invalid_metadata_denied(self):
        for raw in (None, [], "invalid", {"dc.contributor.author": "wrong"},
                    {"dc.contributor.author.orcid": [None, 123]}):
            self.assertFalse(matches_academic_authorship({"orcid": A}, raw))

    def test_normalize_person_uuid(self):
        person = str(uuid.uuid4())
        self.assertEqual(normalize_person_id(person.upper()), person)
        for bad in (None, "not-a-uuid", "00000000-0000-0000-0000-000000000000", person+"extra"):
            self.assertIsNone(normalize_person_id(bad))


class TestFreshInstitutionalAuthorship(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # Ejecuta el servicio real aislando el cliente HTTP y sin tocar DSpace.
        stub = types.ModuleType("clients.dspace_auth_client")
        stub.DSpaceAuthClient = MagicMock
        spec = importlib.util.spec_from_file_location(
            "dspace_service_test_subject",
            Path(__file__).resolve().parents[1] / "micro-services" / "ms4_orchestrator"
            / "services" / "dspace_service.py",
        )
        micro_services = str(Path(__file__).resolve().parents[1] / "micro-services")
        with patch.object(sys, "path", [micro_services, *sys.path]), patch.dict(sys.modules, {
            "clients.dspace_auth_client": stub,
            "services.publication_identity": identity,
        }):
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        self.service = module.DSpaceService()
        self.service.token = "test-token"
        self.uid = str(uuid.uuid4())
        self.person = str(uuid.uuid4())
        self.metadata = {
            "dc.contributor.author": [{"value": "Autor", "authority": self.person, "confidence": 600}]
        }
        self.service.client.get_item = AsyncMock(return_value={
            "uuid": self.uid, "metadata": self.metadata,
        })
        self.service.get_metadata = AsyncMock()
        self.service.save_audit_and_queue = MagicMock(return_value={})
        self.item = {"uuid": self.uid, "title": "Test", "doi": "10.1/test",
                     "abstract": "No disponible", "oaire_resourcetype": "texto::revista::artículo",
                     "all_metadata": self.metadata}
        self.page = {"items": [self.item], "page_info": {"totalElements": 1, "totalPages": 1}}

    async def test_live_metadata_not_cache(self):
        self.assertEqual(await self.service.get_fresh_author_metadata(self.uid), self.metadata)
        self.service.client.get_item.assert_awaited_once_with("test-token", self.uid)
        self.service.get_metadata.assert_not_awaited()

    async def test_live_wrong_identifier_rejected(self):
        self.service.client.get_item.return_value = {"uuid": str(uuid.uuid4()), "metadata": self.metadata}
        self.assertIsNone(await self.service.get_fresh_author_metadata(self.uid))

    async def test_live_discover_fallback_is_uncached(self):
        request = httpx.Request("GET", "https://example.test")
        self.service.client.get_item.side_effect = httpx.HTTPStatusError(
            "Restricted", request=request, response=httpx.Response(403, request=request),
        )
        self.service.get_metadata.return_value = {"uuid": self.uid, "all_metadata": self.metadata}
        self.assertEqual(await self.service.get_fresh_author_metadata(self.uid), self.metadata)
        self.service.get_metadata.assert_awaited_once_with(self.uid, use_cache=False)

    async def test_live_connection_error_does_not_use_cache(self):
        self.service.client.get_item.side_effect = RuntimeError("unavailable")
        with self.assertRaises(RuntimeError):
            await self.service.get_fresh_author_metadata(self.uid)
        self.service.get_metadata.assert_not_awaited()

    async def test_person_scan_reads_correct_metadata(self):
        self.service.client.get_items = AsyncMock(return_value={"_embedded": {"searchResult": {
            "page": {"totalElements": 1, "totalPages": 1},
            "_embedded": {"objects": [{"_embedded": {"indexableObject": {
                "uuid": self.person, "metadata": {"person.identifier.orcid": [{"value": A}]},
            }}}]},
        }}})
        self.assertEqual(await self.service.get_person_orcid_index(), {self.person: A})
        self.assertEqual(self.service.client.get_items.call_args.kwargs["query_params"]["f.entityType"], "Person,equals")

    async def test_complete_fresh_scan_refreshes_index(self):
        self.service.get_all_items = AsyncMock(return_value=self.page)
        self.service.get_person_orcid_index = AsyncMock(return_value={self.person: A})
        result = await self.service.count_missing_metadata_optimized(save_to_db=True, db=object(), use_cache=False)
        kwargs = self.service.save_audit_and_queue.call_args.kwargs
        self.assertEqual(kwargs["author_snapshot"], {self.uid: {("person", self.person)}})
        self.assertEqual(kwargs["person_orcids"], {self.person: A})
        self.assertTrue(result["db_guardado"]["indice_personas_disponible"])

    async def test_cached_scan_does_not_refresh_authorization(self):
        self.service.get_all_items = AsyncMock(return_value=self.page)
        self.service.get_person_orcid_index = AsyncMock()
        await self.service.count_missing_metadata_optimized(save_to_db=True, db=object(), use_cache=True)
        self.assertEqual(self.service.save_audit_and_queue.call_args.kwargs, {"actor_id": None})
        self.service.get_person_orcid_index.assert_not_awaited()

    async def test_incomplete_scan_cannot_publish_author_index(self):
        self.service.get_all_items = AsyncMock(return_value={
            "items": [self.item], "page_info": {"totalElements": 2, "totalPages": 1},
        })
        with self.assertRaisesRegex(RuntimeError, "Escaneo DSpace incompleto"):
            await self.service.count_missing_metadata_optimized(save_to_db=True, db=object(), use_cache=False)
        self.service.save_audit_and_queue.assert_not_called()

    async def test_failed_person_scan_drops_derived_associations(self):
        self.service.get_all_items = AsyncMock(return_value=self.page)
        self.service.get_person_orcid_index = AsyncMock(side_effect=RuntimeError("unavailable"))
        result = await self.service.count_missing_metadata_optimized(save_to_db=True, db=object(), use_cache=False)
        self.assertEqual(self.service.save_audit_and_queue.call_args.kwargs["person_orcids"], {})
        self.assertFalse(result["db_guardado"]["indice_personas_disponible"])


if __name__ == "__main__":
    unittest.main()
