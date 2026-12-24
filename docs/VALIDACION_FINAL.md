# Matriz de verificación final — Agente IA VRIIC

Base: «Levantamiento de requerimientos actualizado», versión propuesta del 17/12/2026. No equivale a ratificación institucional ni a validación de producción. Los 44 RF en alcance y 25 RNF se contrastan con el código; RF-11 y RF-12 están excluidos. Las pruebas referidas son evidencia de diseño y regresión (no de desempeño real del LLM).

## Requisitos FIN de consolidación

| ID | Implementación / evidencia | Prueba de aceptación |
|---|---|---|
| FIN-01 | Reencolado manual crea nuevo Job para etapas fallidas sin borrar intentos anteriores. Se vuelve a recuperar para asegurar vigencia. | test_fin_retry_exhausted_keeps_old_job |
| FIN-02 | Evento y origen controlados en proposal_adapter; rutas experimentales destructivas devuelven 410, Excel aislado sigue disponible. | test_fin_state_event_matrix, rechazo terminal |
| FIN-03 | Curaduría lee DSpace sin caché; aprobación exige campos nuevos exportables; revalidación de todo campo cargado, sin cierre ante conflicto; CSV agrupados y verificación por lote. | test_fin_approval*, test_fin_recheck*, test_csv*, test_reconcile*; prueba importación real pendiente. |
| FIN-04 | Cada fuente DOI debe superar el umbral y no contradecir DOI; match dudoso presenta solo mejor fuente; procedencia por palabra clave y financiación, derechos/licencia/versión. | test_fin_doi_consolidation*, test_observacion5_matching |
| FIN-05 | Solicitud RabbitMQ persistida junto a jobs vía OutboxEvent; reentrega con misma clave y control de respuestas tardías, expiración a 30 min; continuación clasificación. | test_fin_outbox_retry*, prueba broker real y reinicio pendiente. |
| FIN-06 | Escaneo anual incluso con cola existente, zona America/Santiago, CampaignRun persistente y restauración de ejecución no terminada, solo año completado sin fallas; procesa IDs y checkpoint por registro. | test_fin_campaign_checkpoint*, test_fin_scheduled_campaign_scans_even_with_backlog; ensayo real de reinicio pendiente. |
| FIN-07 | Variables de entorno de umbrales, modelo Ollama (archivo docker-compose.final.yml); no se inventa el score faltante ni se interpreta como confianza del LLM. | test_observacion5_matching, build Vue. Calibración pendiente. |
| FIN-08 | Última propuesta por publicación; seis campos, conjuntos separados de original/propuesto/aprobado/verificado, financiación, período de consulta y persistencia del historial en volumen. | test_fin_completeness_union*, test_candidate_selection_ranking. Completitud de cola no extrapolable al repositorio. |
| FIN-09 | Lectura de cola por páginas de 200, sin truncamiento de 1000; reproceso informa errores; verificación de lote por IDs registrados y continúa ante fallos individuales. | Build Vue; test_fin_verify_large_batch_continues_after_individual_failure (1001 registros, una falla individual simulada); ensayo real pendiente. |
| FIN-10 | Regresiones anteriores más suite RBAC, JWT, OIDC, SQL y build automatizado. | Ejecutar workflow Security regression y conservar resultados del commit. |

## Requerimientos funcionales

**I:** implementado, constatado en código (pruebas automatizadas donde existen). **P:** parcial o requiere aclaración. **E:** mecanismo implementado; aceptación depende del entorno/datos institucionales. **X:** excluido. Ningún estado I equivale a una prueba integral en producción.

| ID | Estado | Evidencia / pendiente |
|---|---|---|
| RF-01 | E | MS3 OIDC /auth/login, callback, validación de tokens; comprobar IdP USACH real con cuentas autorizadas. |
| RF-02 | I | MS3 roles Admin, Curador_VRIIC, Academico; test_rbac_matrix. |
| RF-03 | I | MS3 /users, cambio de rol/estado y aprobación de accesos; permisos por matriz fija, no editor arbitrario de permisos. |
| RF-04 | I | common/rbac, route_authorization, validación de rutas y pruebas negativas. |
| RF-05 | E | MS4 DSpaceService.count_missing_metadata_optimized y metadata_snapshot; ejecutar escaneo fresco DSpace real. |
| RF-06 | I | proposal_adapter.completeness_fields y calculate_record_completitud, denominador seis campos. |
| RF-07 | I | EnrichmentProposal.Status y V4_TO_UI_ESTADO; cola, dashboard, revisión y exportación. |
| RF-08 | I | /dspace/enrichment-queue: título, DOI, UUID, falencia, estado y paginación. |
| RF-09 | I | MS1 execute_retrieval, ramas DOI para cinco fuentes. |
| RF-10 | E | Clientes Crossref/OpenAlex/Semantic Scholar/Europe PMC/Unpaywall; verificar credenciales/cuotas y respuestas reales de cada fuente. |
| RF-11 | X | Scopus y WoS excluidos de integración; referencia experimental aparte. |
| RF-12 | X | Extracción de PDF excluida; ratificación institucional pendiente. |
| RF-13 | I | MS1 matching_service y recuperación, umbrales por fuente, consolidación y clusters. |
| RF-14 | I | Búsqueda por título de fuentes compatibles; Unpaywall requiere DOI. |
| RF-15 | E | MS2 clasificación local OCDE/ODS, catálogos y logs; desempeño semántico debe contrastarse con anotadores. |
| RF-16 | I | score_candidate: 0.65 título, 0.20 autor, 0.15 año, pesos disponibles renormalizados y veto; prueba de matching. |
| RF-17 | I | CandidateMatch, FieldProposal, ProposalFunding, keyword_sources en metadatos recuperados. |
| RF-18 | E | scope_publications, autoría ORCID/Person y comprobación vigente previa a validación; comprobar cuentas y autorías DSpace reales. |
| RF-19 | I | /approve /reject /curate, rol curador; pruebas RBAC y conflicto. |
| RF-20 | I | Mismas rutas para Admin; backend controla permisos. |
| RF-21 | I | PATCH/curate incluye edición de OCDE/ODS mediante códigos del catálogo de MS2, hasta 2 por esquema, guardado sin aprobar, procedencia y auditoría por campo, protección de originales y cambios externos. Prueba de aceptación UI pendiente. |
| RF-22 | I | 10 estados formales y Job Fallido, transición por origen/evento; FIN-02 y matriz de prueba. |
| RF-23 | I | CandidateMatch.query_result, Job.last_error y Coincidencia_dudosa; UI validación. |
| RF-24 | I | requeue nueva versión para terminales y presupuesto nuevo de reintentos para fallidos; FIN-01. |
| RF-25 | I | JWT sub, outbox de auditoría MS3, decisiones y actor. |
| RF-26 | I | campos created_at/updated_at/retrieved_at/synced_at/changed_at; UTC persistido. |
| RF-27 | I | CandidateMatch raw_metadata_json/query_result/retrieved_at y query_attempts. |
| RF-28 | I | MS2 LLMClassificationLog.model_version/prompt_template_version; etiqueta configurada, no digest de pesos verificado. |
| RF-29 | I | conjuntos original/proposed/approved/verified del FIN-08; el aumento real necesita carga comprobada. |
| RF-30 | I | ProposalStatusHistory, versiones, FieldProposal, DSpaceSyncLog, Outbox y AuditLog. |
| RF-31 | E | Escaneo guarda total_revisados; dashboard muestra snapshot; confirmar universo de publicaciones DSpace y fecha de escaneo. |
| RF-32 | E | Escaneo registra publicaciones con al menos uno de seis campos objetivo faltantes, completitud y fecha. Dashboard distingue censo del último escaneo y cola; validar contra DSpace real. |
| RF-33 | I | Reportes cuentan últimas versiones por publicación y distinguen propuestas, aprobación, verificación. |
| RF-34 | I | campaign/status y estados de cola, progreso y persistencia de ejecución. |
| RF-35 | I | Actividad reciente en Dashboard Admin vía MS3 y vista de auditoría; panel oculto para Curador/Académico y backend aplica RBAC. |
| RF-36 | I | ValidacionView, AprobacionView y contadores por rol de propuestas pendientes; notificaciones en interfaz, no push/correo. |
| RF-37 | I | /dspace/notifications y campana con actualización periódica; errores de jobs/fuentes, transiciones y campañas, autoría vigente para Académicos, sin exponer auditoría ni excepciones. Prueba de aceptación UI pendiente. |
| RF-38 | I | Campaña manual como única acción global visible, /campaign/start. |
| RF-39 | I | /enrich/{id}, /enrich-by-uuid/{uuid}; ejecución individual. |
| RF-40 | I | Campaña y enrich-next con límites; lista por ID y procesamiento secuencial. |
| RF-41 | E | export_csv_zero_empty_cells, descarga por subconjunto de columnas; confirmar CSV y asignación de campos institucionales en DSpace de prueba. |
| RF-42 | I | MS1 /sources y /sources/{id}/status, admin habilita/deshabilita. |
| RF-43 | I | bloqueo por DSpaceItem, índice único de propuesta activa, handle_detection. |
| RF-44 | E | Consulta viva antes de curaduría, exportación, reemisión y comprobación; no sobrescribe campos que aparezcan externamente. Ensayar cambios reales; no implica monitoreo instantáneo de cada modificación. |
| RF-45 | E | csv_row y agrupación sin valores vacíos, originales no exportados; verificar importación DSpace real y columnas de multivalor. |
| RF-46 | E | mark_as_loaded/reconcile y verificación por lote, comparación de valores actuales, no solo HTTP 200. Prueba real pendiente. |

## Requerimientos no funcionales

| ID | Estado | Evidencia / pendiente |
|---|---|---|
| RNF-01 | I | roles y políticas backend; test_rbac_matrix, test_route_authorization. |
| RNF-02 | I | autorización en rutas de curaduría/exportación y verificación (Admin); pruebas negativas. |
| RNF-03 | I | AuditLog MS3 y outbox, eventos de autenticación/decisiones, restricciones PostgreSQL. |
| RNF-04 | I | JWT firmado, expiración, revocación/introspección y sesiones; test_session_jwt y test_ms3_oidc. |
| RNF-05 | I | inicio de sesión auditado en MS3; test_ms3_oidc. |
| RNF-06 | E | caché, paginación e índices; medir p95/tiempo de cada consulta habitual con volumen ~15.000 y usuarios concurrentes. No afirmar <3 s sin medición. |
| RNF-07 | I | campaña en background, RabbitMQ con solicitudes persistentes, UI y polling; individual usa operación await, medir responsividad UI. |
| RNF-08 | I | scheduler anual configurable y escaneo aun con backlog; zona institucional. |
| RNF-09 | I | aislamiento de errores por fuente y consolidación solo de fuentes válidas. Probar caída real. |
| RNF-10 | I | reintentos acotados, registros de falla, entrega persistente; test_fin_outbox_retry. |
| RNF-11 | E | healthchecks/restart y reintentos son mecanismos, no medición de disponibilidad. Requiere entorno productivo y observación mensual (objetivo 99,9%). |
| RNF-12 | E | software modular, DB/broker y procesamiento por páginas; carga representativa y benchmark de escalabilidad pendientes. |
| RNF-13 | E | vistas Vue coherentes, roles y estados; validación de usabilidad con usuarios representativos pendiente. |
| RNF-14 | E | diseño con feedback, confirmación y coherencia; evaluar heurísticas de Nielsen por inspección estructurada, no solo código. |
| RNF-15 | I | evento auditado, actor autenticado, restricciones y outbox; test_audit_service. |
| RNF-16 | I | procedencia de campos, clasificaciones, log MS2 y versiones. |
| RNF-17 | I | correspondencia ponderada, vocabularios, integridad BD, cotejo con DSpace, curación humana. Validación de calidad empírica pendiente. |
| RNF-18 | I | microservicios desacoplados y API REST; sin cambios internos requeridos en DSpace. |
| RNF-19 | I | clientes de fuentes externas consultan sus API; prueba de conectividad real separada. |
| RNF-20 | I | acceso DSpace vía REST y export CSV; PostgreSQL privado del agente. |
| RNF-21 | E | control de acceso, trazabilidad, curación; revisar aplicabilidad normativa y política institucional con responsables de USACH. No inferir cumplimiento jurídico. |
| RNF-22 | I | estados y transición supervisada; trazabilidad de edición/rechazo, no exportación automática sin aprobación. |
| RNF-23 | E | MS2 Ollama por OLLAMA_BASE_URL y modelo local; verificar que endpoint realmente sea local en instalación final. |
| RNF-24 | I | OLLAMA_MODEL configurable en .env con docker-compose.final.yml, MS2 aislado del resto; repetir pruebas para sustitución concreta. |
| RNF-25 | P | arquitectura modular, README, documentación y código en GitHub; publicación pública y licencia/acceso para comunidad deben comprobarse al cierre. |

## Ejecución de aceptación posterior al despliegue

1. Actualizar exclusivamente feature/consolidacion-final; configurar OLLAMA_MODEL y nombres DSPACE_OCDE_FIELD / DSPACE_ODS_FIELD conforme al catálogo real. Mantener respaldos y no borrar volúmenes. Levantar contenedores, confirmar migration create_all de CampaignRun y permisos MS4.
2. Ejecutar suite de regresión y comprobar estado del workflow del commit. Ensayar autenticación institucional y permisos de los tres perfiles (en particular, curador no accede a auditoría).
3. Ejecutar lote pequeño con DOI, sin DOI, coincidencia dudosa, fallo por fuente; comprobar fuente por campo, score, histórico y modelo. Reencolar tras tres fallos y verificar un Job nuevo.
4. Simular interrupción de RabbitMQ antes de publicar y antes de recibir respuesta; levantar y comprobar reentrega/correlación sin duplicado. Interrumpir y reanudar campaña con PostgreSQL persistente. Revisar casos de cierre parcial / alteración externa.
5. Usar DSpace de pruebas: aprobar, generar CSV, modificar un campo externamente, precomprobar y usar solo lote recién emitido, importar manualmente y verificar cada propuesta. Ensayar lote >1000 y verificar reporte sin ocultar errores.
6. Medir latencias de consultas sobre muestra representativa, disponibilidad mensual, usabilidad y concordancia de dos anotadores. Registrar fecha, versión, hardware, evidencia y resultado por ID. No usar coincidencia con Gemini como validación.

### Configuración de consolidación

Mantener los archivos de seguridad originales. El complemento solo contiene variables operativas no sensibles. En el directorio raíz:

```powershell
docker compose -f docker-compose.yml -f docker-compose.override.yml -f docker-compose.final.yml up -d --build
```

En despliegue TLS, incluir también `-f docker-compose.tls.yml` al final. Si se usa el Compose base sin el complemento, rigen los valores predeterminados del código (Llama 3.1, zona Santiago y umbrales indicados); para cambiarlos desde el archivo .env, incluir el complemento. Configurar los siguientes valores en el .env local:

```dotenv
OLLAMA_MODEL=llama3.1
MATCH_TAU_DOI=0.80
MATCH_TAU_AUTO=0.95
MATCH_TAU_DUBIOUS=0.70
MATCH_TITLE_VETO_MIN=0.50
MATCH_AMBIGUITY_MARGIN=0.05
ANNUAL_CAMPAIGN_TIMEZONE=America/Santiago
ANNUAL_CAMPAIGN_ENABLED=true
ANNUAL_CAMPAIGN_MONTH=4
ANNUAL_CAMPAIGN_DAY=15
ANNUAL_CAMPAIGN_HOUR=2
```

Conservar la etiqueta Ollama efectivamente instalada; `llama3.1` corresponde al modelo de 8B usado durante el desarrollo, verificar con `ollama list`. No modificar las credenciales de infraestructura.
