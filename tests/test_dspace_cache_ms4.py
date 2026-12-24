import os
import sys
import json
import shutil
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from tests.test_utils import import_service_module

DSpaceService = import_service_module("ms4_orchestrator", "services.dspace_service").DSpaceService
router = import_service_module("ms4_orchestrator", "api.dspace_router").router
from fastapi import FastAPI
from fastapi.testclient import TestClient


class TestDSpaceCacheMS4(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # Crear un directorio temporal de caché aislado para los tests
        self.test_cache_dir = tempfile.mkdtemp(prefix="test_cache_dspace_")
        self.env_patcher = patch.dict(os.environ, {"DSPACE_CACHE_DIR": self.test_cache_dir})
        self.env_patcher.start()

    def tearDown(self):
        self.env_patcher.stop()
        if os.path.exists(self.test_cache_dir):
            shutil.rmtree(self.test_cache_dir)

    def test_cache_dir_resolution(self):
        """Verifica que cache_dir resuelve la ruta configurada en DSPACE_CACHE_DIR."""
        service = DSpaceService()
        self.assertEqual(service.cache_dir, os.path.abspath(self.test_cache_dir))
        self.assertTrue(os.path.exists(service.cache_dir))

    async def test_get_all_items_writes_and_reads_cache(self):
        """Verifica que get_all_items guarda en caché y luego lee desde disco evitando llamadas de red."""
        service = DSpaceService()

        # Mock de autenticación y respuesta de DSpace
        service.client.authenticate = AsyncMock(return_value="mock_jwt_token")
        mock_raw_data = {
            "_embedded": {
                "searchResult": {
                    "_embedded": {
                        "objects": [
                            {
                                "_embedded": {
                                    "indexableObject": {
                                        "id": "uuid-test-1234",
                                        "metadata": {
                                            "dc.title": [{"value": "Publicación de Prueba 1"}],
                                            "dc.description.abstract": [{"value": "Resumen de prueba"}],
                                            "dc.identifier.doi": [{"value": "10.1000/182"}],
                                            "oaire.resourceType": [{"value": "texto::revista::artículo"}]
                                        }
                                    }
                                }
                            }
                        ]
                    },
                    "page": {
                        "size": 20,
                        "totalElements": 1,
                        "totalPages": 1,
                        "number": 0
                    }
                }
            }
        }
        service.client.get_items = AsyncMock(return_value=mock_raw_data)

        # 1. Primera consulta: debe consultar API y persistir en disco
        res1 = await service.get_all_items(page=0, size=20, use_cache=True)
        self.assertEqual(len(res1["items"]), 1)
        self.assertEqual(res1["items"][0]["uuid"], "uuid-test-1234")
        self.assertEqual(res1["items"][0]["title"], "Publicación de Prueba 1")
        service.client.get_items.assert_called_once()

        # Verificar que se creó el archivo de página y el archivo individual del ítem
        page_file = os.path.join(self.test_cache_dir, "page_0_size_20.json")
        item_file = os.path.join(self.test_cache_dir, "item_uuid-test-1234.json")
        self.assertTrue(os.path.exists(page_file))
        self.assertTrue(os.path.exists(item_file))

        # 2. Segunda consulta: debe leer de disco sin volver a llamar a get_items
        service.client.get_items.reset_mock()
        res2 = await service.get_all_items(page=0, size=20, use_cache=True)
        self.assertEqual(len(res2["items"]), 1)
        self.assertEqual(res2["items"][0]["uuid"], "uuid-test-1234")
        service.client.get_items.assert_not_called()

        # 3. Tercera consulta con use_cache=False: debe saltarse el disco y llamar a la API
        service.client.get_items.reset_mock()
        res3 = await service.get_all_items(page=0, size=20, use_cache=False)
        self.assertEqual(len(res3["items"]), 1)
        service.client.get_items.assert_called_once()

    async def test_get_metadata_uses_cached_item(self):
        """Verifica que get_metadata recupera el ítem instantáneamente si ya está en caché."""
        service = DSpaceService()

        # Guardamos un ítem simulado en la caché
        item_data = {
            "uuid": "uuid-meta-5678",
            "title": "Metadato en Caché",
            "abstract": "Abstract en disco",
            "doi": "10.1234/test",
            "type": "Article",
            "oaire_resourcetype": "texto::revista::artículo",
            "keywords": ["AI", "DSpace"],
            "uri": "https://sic.usach.cl/handle/123",
            "all_metadata": {}
        }
        item_file = os.path.join(self.test_cache_dir, "item_uuid-meta-5678.json")
        with open(item_file, "w", encoding="utf-8") as f:
            json.dump(item_data, f)

        # Mockear cliente para garantizar que no hace llamadas de red
        service.client.authenticate = AsyncMock(side_effect=Exception("No debe autenticar si está en caché"))
        service.client.get_items = AsyncMock(side_effect=Exception("No debe llamar API si está en caché"))

        result = await service.get_metadata("uuid-meta-5678", use_cache=True)
        self.assertEqual(result["uuid"], "uuid-meta-5678")
        self.assertEqual(result["title"], "Metadato en Caché")

    async def test_get_metadata_finds_item_in_cached_page(self):
        """Verifica que get_metadata encuentra un ítem si está dentro de una página previamente descargada."""
        service = DSpaceService()

        # Guardamos una página simulada en disco que contiene el ítem
        page_data = {
            "items": [
                {
                    "uuid": "uuid-page-9999",
                    "title": "Ítem dentro de página",
                    "abstract": "Resumen página",
                    "doi": "10.9999/page",
                    "oaire_resourcetype": "texto::revista::artículo",
                    "keywords": []
                }
            ],
            "page_info": {"totalPages": 1}
        }
        page_file = os.path.join(self.test_cache_dir, "page_0_size_100.json")
        with open(page_file, "w", encoding="utf-8") as f:
            json.dump(page_data, f)

        service.client.authenticate = AsyncMock(side_effect=Exception("No debe llamar API"))
        service.client.get_items = AsyncMock(side_effect=Exception("No debe llamar API"))

        result = await service.get_metadata("uuid-page-9999", use_cache=True)
        self.assertEqual(result["uuid"], "uuid-page-9999")
        self.assertEqual(result["title"], "Ítem dentro de página")

        # Verifica que se generó el item individual en caché para futuras consultas
        item_file = os.path.join(self.test_cache_dir, "item_uuid-page-9999.json")
        self.assertTrue(os.path.exists(item_file))

    def test_cache_stats_and_clear(self):
        """Verifica los métodos de estadísticas y limpieza de caché."""
        service = DSpaceService()

        # Crear archivos de prueba en caché
        with open(os.path.join(self.test_cache_dir, "page_0_size_20.json"), "w") as f:
            f.write('{"test": true}')
        with open(os.path.join(self.test_cache_dir, "item_123.json"), "w") as f:
            f.write('{"test": true}')

        stats = service.get_cache_stats()
        self.assertEqual(stats["total_files"], 2)
        self.assertEqual(stats["page_files"], 1)
        self.assertEqual(stats["item_files"], 1)
        self.assertGreater(stats["size_bytes"], 0)

        # Limpiar sólo ítems
        del_items = service.clear_cache(clear_pages=False, clear_items=True)
        self.assertEqual(del_items["deleted_files"], 1)
        stats2 = service.get_cache_stats()
        self.assertEqual(stats2["page_files"], 1)
        self.assertEqual(stats2["item_files"], 0)

        # Limpiar todo
        del_all = service.clear_cache(clear_pages=True, clear_items=True)
        self.assertEqual(del_all["deleted_files"], 1)
        stats3 = service.get_cache_stats()
        self.assertEqual(stats3["total_files"], 0)

    def test_dspace_router_cache_endpoints(self):
        """Verifica que el router expone los endpoints de caché y acepta use_cache."""
        app = FastAPI()
        app.include_router(router)
        create_signed_jwt = import_service_module("ms4_orchestrator", "common.rbac").create_signed_jwt
        admin_headers = {"Authorization": f"Bearer {create_signed_jwt('Admin')}"}
        client = TestClient(app, headers=admin_headers)

        # 1. Endpoint de estadísticas de caché
        resp_stats = client.get("/dspace/cache/stats")
        self.assertEqual(resp_stats.status_code, 200)
        data = resp_stats.json()
        self.assertIn("total_files", data)
        self.assertIn("page_files", data)

        # 2. Endpoint para limpiar caché
        resp_clear = client.delete("/dspace/cache")
        self.assertEqual(resp_clear.status_code, 200)
        self.assertIn("deleted_files", resp_clear.json())

        # 3. Endpoint de cola con paginación dinámica y filtros
        from unittest.mock import MagicMock
        mock_db = MagicMock()
        mock_query = MagicMock()
        mock_db.query.return_value = mock_query
        mock_query.join.return_value = mock_query
        mock_query.options.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.order_by.return_value = mock_query
        mock_query.offset.return_value = mock_query
        mock_query.limit.return_value = mock_query
        mock_query.count.return_value = 45
        mock_query.all.return_value = []
        
        router_get_db = import_service_module("ms4_orchestrator", "api.dspace_router").get_db
        app.dependency_overrides[router_get_db] = lambda: mock_db
        
        resp_queue = client.get("/dspace/enrichment-queue?page=1&size=15&q=solar&estado=PENDIENTE,EN_PROCESO")
        self.assertEqual(resp_queue.status_code, 200)
        q_data = resp_queue.json()
        self.assertEqual(q_data["total"], 45)
        self.assertEqual(q_data["page"], 1)
        self.assertEqual(q_data["size"], 15)
        self.assertIn("items", q_data)

    def test_parse_item_funding_and_rights(self):
        """Verifica que _parse_item extraiga funding, rights y licencia adecuadamente."""
        service = DSpaceService()
        raw_item = {
            "_embedded": {
                "indexableObject": {
                    "id": "uuid-fund-1",
                    "metadata": {
                        "dc.title": [{"value": "Estudio de Baterías de Litio"}],
                        "dc.description.sponsorship": [{"value": "FONDECYT Regular 1200001"}],
                        "dc.rights": [{"value": "openAccess"}],
                        "dc.rights.uri": [{"value": "http://creativecommons.org/licenses/by/4.0/"}],
                        "dc.subject": [{"value": "Energía"}, {"value": "Litio"}],
                        "dc.identifier.doi": [{"value": "10.1016/j.est.2024.101"}],
                        "oaire.resourceType": [{"value": "texto::revista::artículo"}]
                    }
                }
            }
        }
        parsed = service._parse_item(raw_item)
        self.assertEqual(parsed["uuid"], "uuid-fund-1")
        self.assertEqual(parsed["funding"], ["FONDECYT Regular 1200001"])
        self.assertEqual(parsed["rights"], "openAccess")
        self.assertEqual(parsed["license"], "cc-by")
        self.assertEqual(parsed["keywords"], ["Energía", "Litio"])

    async def test_count_missing_metadata_multi_falencias(self):
        """Verifica que count_missing_metadata_optimized detecte falencias múltiples (funding, rights, license, keywords)."""
        service = DSpaceService()

        # Mockeamos una página con un artículo al que le falta resumen, funding, derechos y licencia
        page_data = {
            "items": [
                {
                    "uuid": "uuid-item-multi",
                    "title": "Investigación Solar",
                    "doi": "10.1000/solar123",
                    "abstract": "No disponible",
                    "keywords": ["Solar"],
                    "all_metadata": {"dc.subject": [{"value": "Solar"}]},
                    "funding": [],
                    "rights": None,
                    "license": None,
                    "oaire_resourcetype": "texto::revista::artículo"
                }
            ],
            "page_info": {"totalPages": 1}
        }
        page_file = os.path.join(self.test_cache_dir, "page_0_size_100.json")
        with open(page_file, "w", encoding="utf-8") as f:
            json.dump(page_data, f)

        service.client.authenticate = AsyncMock(return_value="mock_jwt")
        service.client.get_items = AsyncMock(side_effect=Exception("No debe llamar a la API"))

        res = await service.count_missing_metadata_optimized(save_to_db=False, use_cache=True)
        self.assertGreaterEqual(res["total_candidatos_detectados"], 1)
        self.assertEqual(res["total_sin_financiamiento"], 1)
        self.assertEqual(res["total_objetivo_incompletos"], 1)
        self.assertEqual(res["completitud_objetivo"], 16.67)
        
        # Encontrar candidato
        candidato = next(c for c in res["candidatos_enriquecimiento"] if c["dspace_uuid"] == "uuid-item-multi")
        falencias = candidato["tipo_falencia"]
        self.assertIn("SIN_ABSTRACT_CON_DOI", falencias)
        self.assertIn("SIN_FINANCIAMIENTO", falencias)
        self.assertIn("SIN_DERECHOS_ACCESO", falencias)
        self.assertIn("SIN_LICENCIA", falencias)
        self.assertNotIn("SIN_PALABRAS_CLAVE", falencias)

    async def test_enrich_item_populates_metadatos_recuperados(self):
        """Verifica que enrich_item construya y asigne metadatos_recuperados (incluyendo licencia) al item de la BD."""
        EnrichmentService = import_service_module("ms4_orchestrator", "services.enrichment_service").EnrichmentService
        from unittest.mock import MagicMock

        service = EnrichmentService()
        
        # Mock del cliente MS1
        mock_ms1_resp = {
            "best_source": "crossref",
            "consolidated": {
                "abstract": "Abstract recuperado por CrossRef",
                "author_keywords": ["Inteligencia Artificial", "Minimización"],
                "funding_agency": "ANID FONDECYT 1234567",
                "oa_status": "openAccess",
                "license": "http://creativecommons.org/licenses/by/4.0/",
                "doi": "10.1000/182"
            }
        }
        service.ms1_client.retrieve = AsyncMock(return_value=mock_ms1_resp)
        service.ms2_client.classify = AsyncMock(return_value={
            "area_ocde": ["1.2 Ciencias de la Computación"],
            "area_ods": ["9 Industria, Innovación e Infraestructura"]
        })

        _ms4_models = import_service_module("ms4_orchestrator", "models")
        DSpaceItem = _ms4_models.DSpaceItem
        EnrichmentProposal = _ms4_models.EnrichmentProposal
        Status = _ms4_models.Status
        ProposalStatus = _ms4_models.ProposalStatus
        from tests.test_utils import create_sqlite_test_engine
        from sqlalchemy.orm import sessionmaker

        engine = create_sqlite_test_engine("sqlite:///:memory:")
        Session = sessionmaker(bind=engine)
        Status.metadata.create_all(bind=engine, tables=[t for t in Status.metadata.sorted_tables if t.schema == "ms4_orchestrator"])
        db = Session()
        st_det = Status(name=ProposalStatus.DETECTADA, is_terminal=False)
        db.add(st_det)
        db.flush()
        ds_item = DSpaceItem(uuid_dspace="uuid-test-enrich", doi="10.1000/182", title="Test Publication")
        db.add(ds_item)
        db.flush()
        prop = EnrichmentProposal(id_dspace_item=ds_item.id, id_status=st_det.id, proposal_number=1, is_active=True)
        db.add(prop)
        db.commit()

        result = await service.enrich_item(prop, db, classify_with_ai=True)

        self.assertEqual(result["estado"], "ENRIQUECIDO")
        self.assertEqual(result["tiene_abstract"], True)
        self.assertEqual(result["licencia"], "cc-by")
        self.assertIsNotNone(result["metadatos_recuperados"])
        self.assertEqual(result["metadatos_recuperados"]["abstract"], "Abstract recuperado por CrossRef")
        self.assertEqual(result["metadatos_recuperados"]["funding"], ["ANID FONDECYT 1234567"])
        self.assertEqual(result["metadatos_recuperados"]["access_rights"], "openAccess")
        self.assertEqual(result["metadatos_recuperados"]["license"], "cc-by")
        db.close()

    async def test_classify_excel_template_without_persistence(self):
        """Verifica clasificación OCDE y ODS desde plantilla Excel respetando orden/formato y persist=False."""
        import io
        import openpyxl
        from fastapi.testclient import TestClient

        EnrichmentService = import_service_module("ms4_orchestrator", "services.enrichment_service").EnrichmentService
        ms4_main = import_service_module("ms4_orchestrator", "main")

        wb_in = openpyxl.Workbook()
        ws_in = wb_in.active
        ws_in.title = "Muestra VRIIC"
        ws_in["A1"] = "MUESTRA DE CLASIFICACIÓN"
        ws_in["A2"] = "Subtítulo"
        ws_in.append([])
        ws_in.append([
            "N°", "UUID DSpace", "DOI", "Título de la Publicación", "Resumen (Abstract Original)",
            "Código Disciplina OCDE", "Área / Disciplina OCDE", "Justificación OCDE (Modelo)",
            "Código ODS", "Nombre ODS", "Justificación ODS (Modelo)",
            "Validación VRIIC - OCDE", "Validación VRIIC - ODS", "Observaciones VRIIC",
        ])
        ws_in.append([1, "u-1", "10.1/a", "Pub Uno", "Resumen largo uno sobre agua y energía.", "old", "old", "old", "old", "old", "explicación", None, None, None])
        ws_in.append([2, "u-2", "10.1/b", "Pub Dos", "Resumen largo dos sobre salud pública.", None, None, None, None, None, None, None, None, None])
        buf_in = io.BytesIO()
        wb_in.save(buf_in)
        in_bytes = buf_in.getvalue()

        mock_ms2 = AsyncMock(side_effect=[
            {
                "ocde_categories": [{"codigo_disciplina": "1.05.11", "nombre_disciplina": "Water resources", "justificacion": "Razón OCDE 1"}],
                "ods_categories": [{"numero_ods": "6", "nombre_ods": "Agua limpia y saneamiento", "justificacion": "Razón ODS 1"}],
            },
            {
                "ocde_categories": [{"codigo_disciplina": "3.03.01", "nombre_disciplina": "Public health", "justificacion": "Razón OCDE 2"}],
                "ods_categories": [{"numero_ods": "3", "nombre_ods": "Salud y Bienestar", "justificacion": "Razón ODS 2"}],
            },
        ])

        svc = EnrichmentService()
        svc.ms2_client.classify = mock_ms2
        out_bytes = await svc.classify_excel_template(in_bytes)

        self.assertEqual(mock_ms2.call_count, 2)
        for call in mock_ms2.call_args_list:
            self.assertFalse(call.kwargs.get("persist", True))

        wb_out = openpyxl.load_workbook(io.BytesIO(out_bytes))
        ws_out = wb_out["Muestra VRIIC"]
        self.assertEqual(ws_out.cell(5, 2).value, "u-1")
        self.assertEqual(ws_out.cell(5, 6).value, "1.05.11")
        self.assertEqual(ws_out.cell(5, 7).value, "Water resources")
        self.assertEqual(ws_out.cell(5, 8).value, "Razón OCDE 1")
        self.assertEqual(ws_out.cell(5, 9).value, "ODS 6")
        self.assertEqual(ws_out.cell(5, 10).value, "Agua limpia y saneamiento")
        self.assertEqual(ws_out.cell(5, 11).value, "Razón ODS 1")
        self.assertEqual(ws_out.cell(6, 2).value, "u-2")
        self.assertEqual(ws_out.cell(6, 9).value, "ODS 3")

        # Verificar endpoint POST /dspace/classify-excel con cuerpo binario y desde directorio de evaluación autorizado
        with patch.object(EnrichmentService, "classify_excel_template", new=AsyncMock(return_value=out_bytes)):
            create_signed_jwt = import_service_module("ms4_orchestrator", "common.rbac").create_signed_jwt
            client = TestClient(ms4_main.app, headers={"Authorization": f"Bearer {create_signed_jwt('Admin')}"})
            resp = client.post(
                "/dspace/classify-excel",
                content=in_bytes,
                headers={"Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"},
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.content, out_bytes)

            sample_path = os.path.join(self.test_cache_dir, "muestra_test.xlsx")
            with open(sample_path, "wb") as f_s:
                f_s.write(in_bytes)
            with patch.dict(os.environ, {"EVALUATION_DIR": self.test_cache_dir}):
                resp2 = client.post("/dspace/classify-excel?input_filename=muestra_test.xlsx&overwrite=true")
                self.assertEqual(resp2.status_code, 200)
                self.assertEqual(resp2.content, out_bytes)

if __name__ == "__main__":
    unittest.main()

