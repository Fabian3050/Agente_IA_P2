# Consolidación del ciclo de enriquecimiento

La rama de consolidación conserva la arquitectura MS1 (recuperación), MS2 (clasificación local), MS3 (identidad y auditoría), MS4 (orquestación), DSpace-CRIS, PostgreSQL y RabbitMQ. No modifica ni importa datos directamente al repositorio institucional.

## Flujo operativo

```mermaid
flowchart TD
    D[Detectada] --> R[En recuperación]
    R -->|Coincidencia dudosa| V[Coincidencia dudosa]
    R -->|Candidato aceptado o sin datos| C[En clasificación]
    V -->|Validación humana| C
    V -->|Rechazo| X[Rechazada]
    C --> Q[En revisión]
    R -->|Reintentos agotados| Q
    Q -->|Rechazo| X
    Q -->|Aprobación| A[Aprobada]
    A --> E[Exportada]
    E -->|Verificación parcial o expiración| A
    E -->|Valores confirmados en DSpace| F[Cerrada]
    E -->|Conflicto total| I[Invalidada]
    X -->|Solicitud explícita de reproceso| D2[Nueva versión Detectada]
```

Las versiones terminales son históricas. El rechazo conserva FieldProposal, categorías, financiamiento y auditoría. Una nueva versión se crea mediante reencolado explícito; no se reactivan automáticamente rechazos por escaneo. La campaña es el único mecanismo global visible de enriquecimiento. La ejecución individual se mantiene para casos específicos.

## Exportación y carga

1. El curador aprueba o edita y aprueba. No se editan las clasificaciones por este endpoint.
2. La exportación agrupa por combinación de campos aprobados no vacíos y excluye campos originales presentes, pendientes, rechazados, invalidados o cargados. Las columnas son nombres de metadatos de DSpace y el identificador es id.
3. Antes de la exportación y de la importación, MS4 consulta DSpace sin caché. Si la lectura falla, la operación no se autoriza. Solo debe importarse el archivo recién generado en la comprobación previa.
4. El administrador importa externamente en DSpace. Después, verifica la carga desde Aprobación. Los valores encontrados se comparan campo por campo; no basta con un código HTTP 200. La carga parcial devuelve a Aprobada para reexportar el resto.
5. El log conserva los lotes exportados, fechas y verificaciones. Los datos históricos no se eliminan.

**Configuración pendiente de confirmar en la instalación real:** DSPACE_OCDE_FIELD y DSPACE_ODS_FIELD tienen como valores por defecto area_ocde y area_ods (nombres legados del proyecto). Configurar en el entorno de MS4 los nombres exactos registrados en DSpace antes de cualquier importación, y confirmar delimitador multivaluado. DSPACE_CACHE_TTL_SECONDS (3600) y CSV_EXPIRATION_DAYS (7) son configurables. No realizar importaciones masivas sin una prueba controlada.

## Clasificación y recuperación

MS1 usa las fuentes configuradas y la política de correspondencia existente (umbrales parametrizados). MS4 pasa título, autor, año y títulos alternativos cuando están disponibles. MS2 recibe únicamente título y resumen, como en la evaluación experimental, y puede devolver ODS vacío. La confianza ausente no se sustituye por un valor inventado. No se presenta el puntaje de clasificación como probabilidad calibrada. La ruta individual y la campaña comparten el pipeline; MS4 no consulta directamente Semantic Scholar. Los trabajos registran intentos por etapa y fuente. RabbitMQ conserva la respuesta para reentrega de un job y usa confirmación de publicación.

## Entidades de control

- DSpaceItem 1:N EnrichmentProposal; propuesta 1:N FieldProposal, Job, ProposalStatusHistory, DSpaceSyncLog y ProposalFunding.
- EnrichmentProposal N:M CategoryCatalog mediante ItemCategory.
- OutboxEvent registra eventos de auditoría transaccionales con entrega a MS3.
- QueueResponse conserva la respuesta del job en MS1; CampaignScheduleRun registra el año completado en la ejecución automática. Ambas tablas son aditivas y se crean al iniciar los servicios.

## Pruebas

```sh
python -m pip install -r requirements.txt pytest pika python-multipart
python -m pytest -q tests
cd frontend
npm ci
npm run build
```

La regresión incluye control de roles, transiciones, expiración de CSV, verificación parcial, conservación del rechazo y exclusión de campos preexistentes. La integración real requiere verificar DSpace, PostgreSQL, RabbitMQ, Ollama y el navegador del entorno de despliegue. Las métricas analíticas no deben incorporar actividad sintética. Los datos sin medición se exponen como no disponibles.
