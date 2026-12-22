# Control de Acceso Basado en Roles (RBAC) — SEG-01

Documentación técnica de la arquitectura de autorización del sistema **Agente IA P2** en sus cuatro microservicios (`MS1`, `MS2`, `MS3`, `MS4`) y su alineación con el frontend (`MonitoreoView.vue`).

---

## 1. Descripción de los Roles

El sistema define tres roles institucionales en `micro-services/common/rbac.py`:

1. **`Admin` (Administrador)**
   - Rol con acceso completo a la configuración del sistema, gestión de usuarios y roles, habilitación/deshabilitación de fuentes académicas, consulta de auditoría inmutable, ejecución de campañas masivas de enriquecimiento, detección masiva con persistencia y confirmación manual de carga institucional en DSpace-CRIS.
2. **`Curador_VRIIC` (Curador)**
   - Rol operativo encargado de la revisión y curaduría bibliográfica individual: consulta de publicaciones y métricas, validación de publicaciones, revisión de coincidencias, modificación/aprobación/rechazo/reprocesamiento de propuestas, ejecución de enriquecimiento individual y generación de archivos CSV.
   - No tiene permisos para operaciones masivas de campaña o persistencia masiva, confirmación de carga institucional, administración de usuarios, configuración de fuentes ni consulta de auditoría.
3. **`Academico` (Académico)**
   - Rol restringido a investigadores autenticados (identificados mediante ORCID).
   - Posee vista limitada en el dashboard general, consulta únicamente sus propias publicaciones y puede validar únicamente sus propias publicaciones. No puede ejecutar enriquecimiento, curaduría, exportación CSV ni administración.

---

## 2. Matriz de Permisos Aprobada

| Funcionalidad | Administrador (`Admin`) | Curador (`Curador_VRIIC`) | Académico (`Academico`) |
|---|---|---|---|
| Visualizar dashboard general | Sí | Sí | Limitado |
| Consultar publicaciones | Sí | Sí | Propias |
| Validar publicaciones propias | Sí | Sí | Sí |
| Revisar coincidencias bibliográficas | Sí | Sí | No |
| Modificar metadatos propuestos | Sí | Sí | No |
| Aprobar propuestas | Sí | Sí | No |
| Rechazar propuestas | Sí | Sí | No |
| Autorizar reprocesamiento | Sí | Sí | No |
| Ejecutar enriquecimiento individual | Sí | Sí | No |
| Ejecutar campañas de enriquecimiento / detección masiva | Sí | No | No |
| Generar archivos CSV | Sí | Sí | No |
| Confirmar carga / pre-import check / cierre de propuestas | Sí | No | No |
| Gestionar usuarios y roles | Sí | No | No |
| Configurar fuentes académicas | Sí | No | No |
| Configurar el sistema / caché / reportes analíticos | Sí | No | No |
| Consultar auditoría del sistema | Sí | No | No |

---

## 3. Política de Denegación por Defecto

La autorización centralizada reside en `micro-services/common/rbac.py`:

- **Normalización estricta (`normalize_role`)**:
  - Mapea variantes válidas hacia los tres roles canónicos (`Admin`, `Curador_VRIIC`, `Academico`).
  - Si el rol está ausente (`None`), vacío o no corresponde a un rol reconocido por el sistema, `normalize_role()` retorna `None` (no se asigna ningún rol por defecto).
- **Validación explícita (`require_roles`)**:
  - Cada endpoint protegido declara explícitamente los roles autorizados mediante dependencias FastAPI (`require_admin`, `require_curator_or_admin`, `require_any_authenticated`).
  - No existe autorización implícita ni comodín para el rol `Admin`; si `normalized_role` es `None` o no pertenece a `allowed_roles`, se rechaza la solicitud con `403 Forbidden`.
- **Alineación Frontend-Backend (`frontend/src/views/MonitoreoView.vue`)**:
  - Los botones de operaciones masivas (`scanAndPopulateMissing` y `runAgentOnAll`) están ocultos mediante `v-if="isAdmin"` y protegidos al inicio de cada función con `if (!isAdmin.value) return`, evitando llamadas que resultarían en `403` desde el backend.

---

## 4. Códigos de Respuesta HTTP

| Código | Significado en el sistema |
|---|---|
| `200 OK` / `201 Created` | Solicitud autenticada y autorizada según la matriz de permisos. |
| `401 Unauthorized` | Falta el encabezado `Authorization: Bearer <token>`, el formato es inválido, el token expiró o la firma HMAC es inválida. |
| `403 Forbidden` | El token es válido, pero el rol del usuario es desconocido/ausente (denegación por defecto), no está autorizado para el endpoint/operación o intenta validar/consultar una publicación que no le pertenece (`Academico`). |

---

## 5. Inventario y Clasificación de Endpoints REST

> Los endpoints clasificados como **Interno** quedan registrados como pendientes de protección efectiva mediante autenticación servicio-a-servicio (**SEG-07**) y restricciones de exposición en red/gateway (**SEG-08**).

### 5.1 MS1 — Recuperación de Metadatos (`ms1_retrieval`, puerto `8001`)

| Método | Ruta | Funcionalidad | Categoría | Roles / Autorización |
|---|---|---|---|---|
| `GET` | `/health` | Verificación de salud del servicio | **Público** | Sin autenticación |
| `GET` | `/sources` | Listar fuentes académicas y métricas | **Protegido** | `Admin`, `Curador_VRIIC` |
| `GET` | `/sources/{source_name}/ping` | Probar conectividad hacia una API externa | **Protegido** | `Admin`, `Curador_VRIIC` |
| `PATCH` | `/sources/{source_id}/status` | Habilitar o deshabilitar fuente académica | **Protegido** | `Admin` |
| `POST` | `/retrieve` | Ejecutar protocolo de recuperación multi-fuente | **Interno** | Pendiente SEG-07 / SEG-08 |
| `GET` | `/metadata/search` | Búsqueda directa de metadatos por título | **Interno** | Pendiente SEG-07 / SEG-08 |
| `GET` | `/metadata/doi/{doi}` | Búsqueda directa de metadatos por DOI | **Interno** | Pendiente SEG-07 / SEG-08 |
| `GET` | `/metadata/exact_title` | Búsqueda por coincidencia exacta de título | **Interno** | Pendiente SEG-07 / SEG-08 |
| `GET` | `/unpaywall/doi/{doi}` | Consulta Unpaywall por DOI | **Interno** | Pendiente SEG-07 / SEG-08 |
| `GET` | `/unpaywall/search` | Búsqueda Unpaywall por título | **Interno** | Pendiente SEG-07 / SEG-08 |

### 5.2 MS2 — Clasificación OCDE / ODS (`ms2_classification`, puerto `8002`)

| Método | Ruta | Funcionalidad | Categoría | Roles / Autorización |
|---|---|---|---|---|
| `GET` | `/health` | Verificación de salud del servicio | **Público** | Sin autenticación |
| `GET` | `/model-info` | Consultar modelo Ollama activo e instalados | **Interno** | Pendiente SEG-07 / SEG-08 |
| `GET` | `/categories` | Consultar catálogo parametrizado OCDE/ODS | **Interno** | Pendiente SEG-07 / SEG-08 |
| `POST` | `/classify` | Clasificación jerárquica OCDE + ODS con LLM | **Interno** | Pendiente SEG-07 / SEG-08 |
| `POST` | `/direct` | Clasificación directa auxiliar | **Interno** | Pendiente SEG-07 / SEG-08 |
| `POST` | `/generate` | Inferencia directa hacia Ollama | **Interno** | Pendiente SEG-07 / SEG-08 |

### 5.3 MS3 — Autenticación, RBAC y Auditoría (`ms3_auth`, puerto `8003`)

| Método | Ruta | Funcionalidad | Categoría | Roles / Autorización |
|---|---|---|---|---|
| `GET` | `/health` | Verificación de salud del servicio | **Público** | Sin autenticación |
| `GET` | `/auth/login` | Inicio de flujo de autenticación | **Público** | Sin autenticación |
| `GET` | `/auth/sso/login` | Portal/redirección de login OIDC | **Público** | Sin autenticación |
| `GET` | `/auth/sso/authorize` | Autorización SSO institucional | **Público** | Sin autenticación |
| `GET` | `/auth/callback` | Callback OIDC y emisión de JWT | **Público** | Sin autenticación |
| `POST` | `/auth/oidc/token` | Intercambio de código/token OIDC | **Público** | Sin autenticación |
| `POST` | `/auth/mock-login` | Login simulado para pruebas locales | **Desarrollo** | Solo desarrollo (deshabilitar en producción) |
| `GET` | `/auth/me` | Perfil del usuario autenticado | **Protegido** | `Admin`, `Curador_VRIIC`, `Academico` |
| `POST` | `/auth/users` | Crear usuario manualmente | **Protegido** | `Admin` |
| `GET` | `/auth/users` | Listar usuarios y solicitudes | **Protegido** | `Admin` |
| `PATCH` | `/auth/users/{user_id}` | Editar usuario o rol | **Protegido** | `Admin` |
| `POST` | `/auth/users/{user_id}/approve` | Aprobar solicitud de acceso | **Protegido** | `Admin` |
| `POST` | `/auth/users/{user_id}/reject` | Rechazar solicitud de acceso | **Protegido** | `Admin` |
| `PATCH` | `/auth/users/{user_id}/status` | Activar o desactivar usuario | **Protegido** | `Admin` |
| `GET` | `/audit/` | Listar registros globales de auditoría | **Protegido** | `Admin` |
| `GET` | `/audit/{item_id}` | Consultar trazabilidad de una propuesta | **Protegido** | `Admin` |
| `POST` | `/audit/` | Registrar evento inmutable desde MS4/Outbox | **Interno** | Pendiente SEG-07 / SEG-08 |
| `POST` | `/auth/introspect` | Introspección de token JWT entre servicios | **Interno** | Pendiente SEG-07 / SEG-08 |
| `GET` | `/auth/verify-role` | Verificación de rol entre servicios | **Interno** | Pendiente SEG-07 / SEG-08 |

### 5.4 MS4 — Orquestación e Integración DSpace-CRIS (`ms4_orchestrator`, puerto `8000`)

#### Rutas principales (`main.py`)

| Método | Ruta | Funcionalidad | Categoría | Roles / Autorización |
|---|---|---|---|---|
| `GET` | `/health` | Verificación de salud del servicio | **Público** | Sin autenticación |
| `POST` | `/detect` | Detección e idempotencia temprana individual | **Protegido** | `Admin`, `Curador_VRIIC` |
| `POST` | `/pipeline/{item_id}` | Ejecutar pipeline individual (MS1 + MS2) | **Protegido** | `Admin`, `Curador_VRIIC` |
| `POST` | `/curate/{item_id}` | Aplicar decisión de curaduría | **Protegido** | `Admin`, `Curador_VRIIC` |
| `POST` | `/export-csv` | Exportar lotes CSV sin celdas vacías | **Protegido** | `Admin`, `Curador_VRIIC` |
| `POST` | `/batches/{batch_filename}/pre-import-check` | Verificación previa a carga DSpace | **Protegido** | `Admin` |

#### Rutas V3 (`proposals_v3_router.py`)

| Método | Ruta | Funcionalidad | Categoría | Roles / Autorización |
|---|---|---|---|---|
| `POST` | `/v3/proposals/detect` | Detectar publicación individual | **Protegido** | `Admin`, `Curador_VRIIC` |
| `POST` | `/v3/proposals/detect-missing` | Detección masiva de publicaciones incompletas | **Protegido** | `Admin` |
| `GET` | `/v3/proposals/` | Listar propuestas v3 | **Protegido** | `Admin`, `Curador_VRIIC` |
| `GET` | `/v3/proposals/{item_id}` | Consultar detalle de propuesta v3 | **Protegido** | `Admin`, `Curador_VRIIC` |
| `POST` | `/v3/proposals/{item_id}/dispatch-async` | Despacho asíncrono individual vía RabbitMQ | **Protegido** | `Admin`, `Curador_VRIIC` |
| `POST` | `/v3/proposals/{item_id}/curate` | Curaduría individual de propuesta | **Protegido** | `Admin`, `Curador_VRIIC` |
| `POST` | `/v3/proposals/export-csv` | Generar lotes CSV aprobados | **Protegido** | `Admin`, `Curador_VRIIC` |
| `POST` | `/v3/proposals/{item_id}/mark-loaded` | Confirmación manual de carga en DSpace-CRIS | **Protegido** | `Admin` *(y futuro servicio interno SEG-07)* |
| `POST` | `/v3/proposals/{item_id}/mark-closed` | Cierre manual de propuesta | **Protegido** | `Admin` *(y futuro servicio interno SEG-07)* |

#### Rutas DSpace y Orquestación (`dspace_router.py`)

| Método | Ruta | Funcionalidad | Categoría | Roles / Autorización |
|---|---|---|---|---|
| `GET` | `/dspace/enrichment-queue` | Consultar publicaciones en cola (propias si Académico) | **Protegido** | `Admin`, `Curador_VRIIC`, `Academico` (ORCID) |
| `GET` | `/dspace/enrichment-queue/stats` | KPIs de cola (limitado si Académico) | **Protegido** | `Admin`, `Curador_VRIIC`, `Academico` (ORCID) |
| `GET` | `/dspace/dashboard-stats` | Dashboard general (limitado si Académico) | **Protegido** | `Admin`, `Curador_VRIIC`, `Academico` (ORCID) |
| `GET` | `/dspace/validation-records` | Listar registros pendientes de validación | **Protegido** | `Admin`, `Curador_VRIIC`, `Academico` (ORCID) |
| `POST` | `/dspace/validation-records/{item_id}/validate` | Validar publicación (propia si Académico) | **Protegido** | `Admin`, `Curador_VRIIC`, `Academico` (ORCID) |
| `GET` | `/dspace/items` | Consultar ítems desde DSpace/caché | **Protegido** | `Admin`, `Curador_VRIIC` |
| `GET` | `/dspace/items/{item_id}` | Consultar ítem individual de DSpace | **Protegido** | `Admin`, `Curador_VRIIC` |
| `GET` | `/dspace/count-missing` | Escaneo de metadatos faltantes (`save_to_db=false` lectura; `save_to_db=true` persistencia masiva) | **Protegido** | `Admin`, `Curador_VRIIC` (`save_to_db=false`) / `Admin` (`save_to_db=true`) |
| `POST` | `/dspace/enrichment-queue/{item_id}/approve` | Aprobar propuesta | **Protegido** | `Admin`, `Curador_VRIIC` |
| `POST` | `/dspace/enrichment-queue/{item_id}/reject` | Rechazar propuesta | **Protegido** | `Admin`, `Curador_VRIIC` |
| `POST` | `/dspace/enrichment-queue/{item_id}/open` | Registrar apertura para revisión | **Protegido** | `Admin`, `Curador_VRIIC` |
| `POST` | `/dspace/enrichment-queue/{item_id}/requeue` | Autorizar reprocesamiento | **Protegido** | `Admin`, `Curador_VRIIC` |
| `PATCH` | `/dspace/enrichment-queue/{item_id}` | Modificar metadatos propuestos | **Protegido** | `Admin`, `Curador_VRIIC` |
| `GET` | `/dspace/enrichment-queue/export-csv/preview` | Previsualizar exportación CSV | **Protegido** | `Admin`, `Curador_VRIIC` |
| `POST` | `/dspace/enrichment-queue/export-csv` | Generar CSV de propuestas aprobadas | **Protegido** | `Admin`, `Curador_VRIIC` |
| `POST` | `/dspace/enrich/{item_id}` | Enriquecimiento individual por ID | **Protegido** | `Admin`, `Curador_VRIIC` |
| `POST` | `/dspace/enrich-by-uuid/{dspace_uuid}` | Enriquecimiento individual por UUID | **Protegido** | `Admin`, `Curador_VRIIC` |
| `GET` | `/dspace/campaign/status` | Consultar estado de campaña | **Protegido** | `Admin`, `Curador_VRIIC` |
| `POST` | `/dspace/enrich-next` | Ejecución de enriquecimiento por lotes | **Protegido** | `Admin` |
| `POST` | `/dspace/campaign/start` | Iniciar campaña anual de enriquecimiento | **Protegido** | `Admin` |
| `POST` | `/dspace/campaign/stop` | Detener campaña en ejecución | **Protegido** | `Admin` |
| `POST` | `/dspace/campaign/reset` | Restablecer estado de campaña | **Protegido** | `Admin` |
| `GET` | `/dspace/cache/stats` | Estadísticas de caché local | **Protegido** | `Admin` |
| `DELETE` | `/dspace/cache` | Limpiar caché local | **Protegido** | `Admin` |
| `GET` | `/dspace/metrics-history` | Histórico de métricas | **Protegido** | `Admin` |
| `GET` | `/dspace/reports/analytics` | Analítica institucional de reportes | **Protegido** | `Admin` |
| `POST` | `/dspace/generate-vriic-sample` | Generar muestra VRIIC en Excel | **Protegido** | `Admin` |
| `POST` | `/dspace/reset-classifications` | Reiniciar clasificaciones OCDE/ODS | **Protegido** | `Admin` |
| `GET` | `/dspace/download-vriic-sample` | Descargar Excel de muestra VRIIC | **Protegido** | `Admin` |
| `POST` | `/dspace/classify-excel` | Clasificar plantilla Excel vía MS2 | **Protegido** | `Admin` |

---

## 6. Pruebas Automatizadas Asociadas (SEG-01)

La suite [`tests/test_rbac_matrix.py`](../../tests/test_rbac_matrix.py) verifica de forma automatizada:

- Rechazo de solicitudes sin autenticación (`401`) en endpoints protegidos, incluyendo `/detect`, `/pipeline/{id}` y `/curate/{id}`.
- Política de denegación por defecto (`403`) para tokens sin rol (`role=None`) o con rol desconocido (`Invitado`).
- Eliminación efectiva de los endpoints heredados `/items/` (`404`).
- Aislamiento del rol `Academico`: acceso restringido a sus propias publicaciones (filtrado por ORCID), vista limitada en dashboard y rechazo (`403`) en curaduría, exportación CSV, campañas y auditoría.
- Restricciones del rol `Curador_VRIIC`:
  - Permitido (`200`): consulta sin persistencia (`GET /dspace/count-missing?save_to_db=false`), curaduría (`/curate/{id}`), detección individual (`/detect`), rechazo/exportación CSV.
  - Denegado (`403`): detección masiva con persistencia (`GET /dspace/count-missing?save_to_db=true`), verificación previa a la carga (`POST /batches/{batch_filename}/pre-import-check`), detección masiva V3 (`/v3/proposals/detect-missing`), ejecución por lotes (`/dspace/enrich-next`), confirmación de carga/cierre (`/mark-loaded`, `/mark-closed`), campañas, usuarios, fuentes y auditoría (`/audit/`, `/audit/{item_id}`).
- Acceso exclusivo del rol `Admin` (`200`) a operaciones administrativas, incluyendo detección masiva con persistencia (`save_to_db=true`) y consulta de auditoría global y por publicación (`/audit/`, `/audit/{item_id}`).
