"""SEG-04: verifica al iniciar que cada operación HTTP declara la política aprobada.

Las rutas internas se registran explícitamente, pero su autenticación y su
aislamiento de red corresponden a SEG-07 y SEG-08.
"""
from fastapi.routing import APIRoute

try:
    # FastAPI con inclusión diferida de routers.
    from fastapi.routing import iter_route_contexts
except ImportError:
    # Versiones con rutas aplanadas durante include_router().
    def iter_route_contexts(routes):
        return iter(routes)


ADMIN = frozenset({"Admin"})
CURATION = ADMIN | {"Curador_VRIIC"}
AUTHENTICATED = CURATION | {"Academico"}

PUBLIC = "public"
INTERNAL = "internal"
DEVELOPMENT = "development"


def _policy(*groups):
    result = {}
    for permission, routes in groups:
        for method_path in routes.splitlines():
            if not method_path.strip():
                continue
            method, path = method_path.split()
            key = (method, path)
            if key in result:
                raise RuntimeError(f"Ruta duplicada en política: {method} {path}")
            result[key] = permission
    return result


ROUTE_POLICIES = {
    "ms1": _policy(
        (PUBLIC, "GET /health"),
        (INTERNAL, """
POST /retrieve
GET /metadata/search
GET /metadata/doi/{doi:path}
GET /metadata/exact_title
GET /unpaywall/doi/{doi:path}
GET /unpaywall/search
"""),
        (CURATION, """
GET /sources
GET /sources/{source_name}/ping
"""),
        (ADMIN, "PATCH /sources/{source_id}/status"),
    ),
    "ms2": _policy(
        (PUBLIC, "GET /health"),
        (INTERNAL, """
GET /model-info
GET /categories
POST /classify
POST /classify/direct
POST /ollama/generate
"""),
    ),
    "ms3": _policy(
        (PUBLIC, """
GET /health
GET /auth/login
GET /auth/sso/login
GET /auth/sso/authorize
GET /auth/callback
POST /auth/callback
"""),
        (DEVELOPMENT, "POST /auth/mock-login"),
        (INTERNAL, """
POST /audit/
POST /auth/introspect
GET /auth/verify-role
"""),
        (AUTHENTICATED, "GET /auth/me\nPOST /auth/logout"),
        (ADMIN, """
GET /audit/
GET /audit/{item_id}
POST /auth/users
GET /auth/users
PATCH /auth/users/{user_id}
POST /auth/users/{user_id}/approve
POST /auth/users/{user_id}/reject
PATCH /auth/users/{user_id}/status
"""),
    ),
    "ms4": _policy(
        (PUBLIC, "GET /health"),
        (AUTHENTICATED, """
GET /dspace/enrichment-queue
GET /dspace/enrichment-queue/stats
GET /dspace/dashboard-stats
GET /dspace/notifications
GET /dspace/validation-records
POST /dspace/validation-records/{item_id}/validate
"""),
        (CURATION, """
POST /detect
POST /pipeline/{item_id}
POST /curate/{item_id}
POST /export-csv
POST /v3/proposals/detect
GET /v3/proposals/
GET /v3/proposals/{item_id}
POST /v3/proposals/{item_id}/dispatch-async
POST /v3/proposals/{item_id}/curate
POST /v3/proposals/export-csv
GET /dspace/items
GET /dspace/items/{item_id}
GET /dspace/count-missing
POST /dspace/enrichment-queue/{item_id}/approve
POST /dspace/enrichment-queue/{item_id}/reject
POST /dspace/enrichment-queue/{item_id}/open
POST /dspace/enrichment-queue/{item_id}/requeue
PATCH /dspace/enrichment-queue/{item_id}
GET /dspace/curation-catalog
GET /dspace/enrichment-queue/export-csv/preview
POST /dspace/enrichment-queue/export-csv
POST /dspace/enrich/{item_id}
POST /dspace/enrich-by-uuid/{dspace_uuid}
GET /dspace/campaign/status
"""),
        (ADMIN, """
POST /batches/{batch_filename}/pre-import-check
POST /batches/{batch_filename}/verify
POST /v3/proposals/detect-missing
POST /v3/proposals/{item_id}/mark-loaded
POST /v3/proposals/{item_id}/mark-closed
POST /dspace/enrich-next
POST /dspace/campaign/start
POST /dspace/campaign/stop
POST /dspace/campaign/reset
GET /dspace/cache/stats
DELETE /dspace/cache
GET /dspace/metrics-history
GET /dspace/reports/analytics
POST /dspace/generate-vriic-sample
POST /dspace/reset-classifications
GET /dspace/download-vriic-sample
POST /dspace/classify-excel
"""),
    ),
}


def mark_role_dependency(dependency, roles):
    """Identifica dependencias RBAC creadas por las fábricas de autorización."""
    dependency.rbac_allowed_roles = frozenset(roles)
    return dependency


def _effective_roles(dependant):
    # Todas las dependencias RBAC de una ruta se ejecutan (intersección).
    role_sets = []
    stack = [dependant]
    while stack:
        node = stack.pop()
        allowed = getattr(node.call, "rbac_allowed_roles", None)
        if allowed is not None:
            role_sets.append(allowed)
        stack.extend(node.dependencies)
    if not role_sets:
        return None
    return frozenset.intersection(*role_sets)


def validate_route_authorization(app, service):
    """Falla en startup ante una ruta no inventariada o permisos divergentes."""
    expected = ROUTE_POLICIES[service]
    seen = set()
    errors = []
    # OpenAPI y documentación automática se controlarán con SEG-08.
    builtin_docs = {
        ("openapi", app.openapi_url),
        ("swagger_ui_html", app.docs_url),
        ("swagger_ui_redirect", app.swagger_ui_oauth2_redirect_url),
        ("redoc_html", app.redoc_url),
    }
    for route in iter_route_contexts(app.routes):
        original = getattr(route, "original_route", route)
        if not isinstance(original, APIRoute):
            if (getattr(route, "name", None), getattr(route, "path", None)) not in builtin_docs:
                errors.append(f"Tipo de ruta no contemplado: {getattr(route, 'path', None)}")
            continue
        roles = _effective_roles(route.dependant)
        for method in route.methods:
            key = (method, route.path)
            label = f"{method} {route.path}"
            if key in seen:
                errors.append(f"Ruta registrada más de una vez: {label}")
            seen.add(key)
            if key not in expected:
                errors.append(f"Ruta no inventariada: {label}")
                continue
            policy = expected[key]
            required = policy if isinstance(policy, frozenset) else None
            if roles != required:
                errors.append(f"Política RBAC incorrecta: {label}")
    for method, path in sorted(set(expected) - seen):
        errors.append(f"Ruta inventariada ausente: {method} {path}")
    if errors:
        raise RuntimeError(f"{service}: autorización de rutas inválida: " + "; ".join(errors))
