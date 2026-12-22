import uuid
from html import escape
from typing import Optional, List, Dict, Any
from urllib.parse import urlencode
from fastapi import APIRouter, Cookie, Depends, HTTPException, Query, Response, status
from fastapi.responses import JSONResponse, RedirectResponse, HTMLResponse
from sqlalchemy.orm import Session

from common.database import get_db
from common.service_auth import require_introspection_client, require_ms4_audit_writer
from config import auth_config
from models import (
    User, Role, UserDTO, TokenResponseDTO,
    OIDCCallbackRequest, MockLoginRequest,
    TokenIntrospectRequest, TokenIntrospectResponse,
    CreateUserRequest, UpdateUserRequest, ApproveUserRequest
)
from services.audit_service import MS3AuditWorker
from services.oidc_service import oidc_service
from security import require_admin, require_any_authenticated
from common.rbac import get_current_claims
from common.session_jwt import JWTValidationError
from services.session_service import register_session, resolve_session, revoke_user_sessions, identity_snapshot, utcnow
from models import AuthSession

router = APIRouter(prefix="/auth", tags=["Authentication & RBAC"])
audit_worker = MS3AuditWorker()
OIDC_TX_COOKIE = "ms3_oidc_tx"


def _require_mock_enabled() -> None:
    """Rechaza con HTTP 404 cualquier endpoint de autenticación simulada si no está habilitado en dev/test."""
    if not auth_config.is_mock_allowed:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")


# -----------------------------------------------------------------------------
# 1. FLUJO OAUTH 2.0 / OPENID CONNECT (AUTHORIZATION CODE + PKCE + STATE + NONCE)
# -----------------------------------------------------------------------------

@router.get("/login")
def login(
    redirect_uri: Optional[str] = Query(None, description="URI de redirección post-login"),
    auto_redirect: bool = Query(False, description="Redirigir automáticamente (HTTP 307) o retornar URL JSON")
):
    """
    Inicia el flujo de autenticación OpenID Connect (OIDC) con el proveedor institucional.
    Genera state, nonce y PKCE (S256), valida redirect_uri y vincula la transacción mediante cookie HttpOnly.
    """
    try:
        tx = oidc_service.create_auth_transaction(redirect_uri=redirect_uri)
    except ValueError as ex:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Solicitud inválida")

    try:
        auth_url = oidc_service.get_authorization_url(
            state=tx["state"],
            redirect_uri=tx["redirect_uri"],
            nonce=tx["nonce"],
            code_challenge=tx["code_challenge"],
            code_challenge_method=tx["code_challenge_method"],
        )
    except Exception:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="No se pudo iniciar la autenticación con el proveedor OIDC.")

    if auto_redirect:
        resp: Response = RedirectResponse(url=auth_url, status_code=status.HTTP_307_TEMPORARY_REDIRECT)
    else:
        resp = JSONResponse(content={
            "authorization_url": auth_url,
            "protocol": "OpenID Connect 1.0 / OAuth 2.0 + PKCE",
            "response_type": "code",
            "scope": oidc_service.scopes,
        })

    resp.set_cookie(
        key=OIDC_TX_COOKIE,
        value=tx["tx_binding_id"],
        max_age=300,
        httponly=True,
        samesite="lax",
        secure=auth_config.is_production,
        path="/",
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


# -----------------------------------------------------------------------------
# PORTAL INTERACTIVO SSO INSTITUCIONAL USACH (OIDC / OAUTH 2.0)
# -----------------------------------------------------------------------------

@router.get("/sso/login", response_class=HTMLResponse)
def sso_login_page(
    redirect_uri: str = Query("http://localhost:5173/", description="URI de redirección"),
    state: Optional[str] = Query(None, description="Estado de seguridad anti-CSRF"),
    nonce: Optional[str] = Query(None, description="Nonce OIDC"),
    code_challenge: Optional[str] = Query(None, description="PKCE code_challenge"),
    client_id: Optional[str] = Query("agente-ia-dspace-cris", description="ID de cliente OAuth"),
    scope: Optional[str] = Query("openid profile email", description="Scopes solicitados"),
    ms3_oidc_tx: Optional[str] = Cookie(default=None),
):
    """
    Portal interactivo SSO institucional (exclusivo para desarrollo/testing con MOCK_OIDC_ENABLED=true).
    """
    _require_mock_enabled()
    try:
        tx = oidc_service.validate_mock_authorization(
            state, nonce, code_challenge, redirect_uri, ms3_oidc_tx
        )
        redirect_uri = escape(tx["redirect_uri"], quote=True)
        state = escape(state, quote=True)
        nonce = escape(tx["nonce"], quote=True)
        code_challenge = escape(code_challenge, quote=True)
    except ValueError as ex:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Solicitud inválida")
    html_content = f"""<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>USACH SSO · Sandbox de desarrollo</title>
  <style>
    :root {{
      --usach-navy: #1a2332;
      --usach-teal: #00aea7;
      --usach-teal-dark: #008f89;
      --usach-orange: #ea7600;
      --usach-bg: #f8fafc;
      --usach-card: #ffffff;
      --usach-border: #e2e8f0;
      --usach-text: #1e293b;
      --usach-muted: #64748b;
    }}
    * {{ box-sizing: border-box; margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif; }}
    body {{
      background: linear-gradient(135deg, #0d1522 0%, #1a2332 60%, #00363a 100%);
      min-height: 100vh;
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 20px;
      color: var(--usach-text);
    }}
    .sso-card {{
      background: var(--usach-card);
      width: 100%;
      max-width: 480px;
      border-radius: 18px;
      box-shadow: 0 25px 50px -12px rgba(0, 0, 0, 0.45);
      overflow: hidden;
      border: 1px solid rgba(255, 255, 255, 0.1);
    }}
    .sso-header {{
      background: var(--usach-navy);
      padding: 28px 24px;
      text-align: center;
      color: white;
      border-bottom: 4px solid var(--usach-teal);
      position: relative;
    }}
    .badge-env {{
      display: inline-block;
      background: rgba(0, 174, 167, 0.2);
      color: #5eead4;
      border: 1px solid rgba(0, 174, 167, 0.4);
      font-size: 11px;
      font-weight: 700;
      padding: 3px 10px;
      border-radius: 20px;
      margin-bottom: 12px;
      letter-spacing: 0.5px;
      text-transform: uppercase;
    }}
    .sso-title {{
      font-size: 20px;
      font-weight: 800;
      letter-spacing: -0.5px;
      margin-bottom: 4px;
    }}
    .sso-subtitle {{
      font-size: 12px;
      color: #94a3b8;
      font-weight: 500;
    }}
    .sso-body {{
      padding: 24px;
    }}
    .consent-banner {{
      background: #f0fdfa;
      border: 1px solid #99f6e4;
      border-radius: 10px;
      padding: 12px 14px;
      margin-bottom: 20px;
      font-size: 12px;
      color: #115e59;
      line-height: 1.4;
    }}
    .consent-banner strong {{
      color: #042f2e;
    }}
    .scopes-list {{
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
      margin-top: 8px;
    }}
    .scope-pill {{
      background: #ccfbf1;
      color: #0f766e;
      font-size: 10px;
      font-weight: 600;
      padding: 2px 8px;
      border-radius: 6px;
    }}
    .quick-title {{
      font-size: 12px;
      font-weight: 700;
      color: var(--usach-muted);
      text-transform: uppercase;
      letter-spacing: 0.5px;
      margin-bottom: 10px;
    }}
    .profiles-grid {{
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 8px;
      margin-bottom: 18px;
    }}
    .profile-btn {{
      background: #f8fafc;
      border: 1px solid var(--usach-border);
      border-radius: 10px;
      padding: 10px 6px;
      font-size: 11px;
      cursor: pointer;
      text-align: center;
      transition: all 0.2s;
    }}
    .profile-btn:hover {{
      background: #f1f5f9;
      border-color: var(--usach-teal);
      transform: translateY(-2px);
    }}
    .profile-btn strong {{
      display: block;
      color: var(--usach-navy);
      font-size: 11px;
      margin-top: 3px;
    }}
    .profile-btn span {{
      display: block;
      font-size: 10px;
      color: var(--usach-muted);
    }}
    .form-group {{
      margin-bottom: 14px;
    }}
    .form-label {{
      display: block;
      font-size: 12px;
      font-weight: 600;
      margin-bottom: 5px;
      color: var(--usach-text);
    }}
    .form-input, .form-select {{
      width: 100%;
      padding: 10px 12px;
      font-size: 13px;
      border: 1px solid var(--usach-border);
      border-radius: 8px;
      background: #f8fafc;
      color: var(--usach-text);
      transition: border-color 0.2s;
    }}
    .form-input:focus, .form-select:focus {{
      outline: none;
      border-color: var(--usach-teal);
      background: white;
      box-shadow: 0 0 0 3px rgba(0, 174, 167, 0.15);
    }}
    .form-row {{
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 10px;
    }}
    .btn-submit {{
      width: 100%;
      padding: 12px;
      background: var(--usach-teal);
      color: white;
      border: none;
      border-radius: 10px;
      font-size: 13px;
      font-weight: 700;
      cursor: pointer;
      transition: background 0.2s, transform 0.1s;
      margin-top: 6px;
      box-shadow: 0 4px 12px rgba(0, 174, 167, 0.3);
    }}
    .btn-submit:hover {{
      background: var(--usach-teal-dark);
    }}
    .btn-submit:active {{
      transform: scale(0.99);
    }}
    .btn-cancel {{
      display: block;
      width: 100%;
      padding: 10px;
      background: transparent;
      color: var(--usach-muted);
      border: 1px solid var(--usach-border);
      border-radius: 10px;
      font-size: 12px;
      font-weight: 600;
      text-align: center;
      text-decoration: none;
      margin-top: 10px;
      cursor: pointer;
      transition: background 0.2s;
    }}
    .btn-cancel:hover {{
      background: #f1f5f9;
      color: var(--usach-text);
    }}
    .sso-footer {{
      padding: 14px 24px;
      background: #f8fafc;
      border-top: 1px solid var(--usach-border);
      text-align: center;
      font-size: 11px;
      color: var(--usach-muted);
    }}
  </style>
</head>
<body>
  <div class="sso-card">
    <div class="sso-header">
      <div class="badge-env">USACH SSO · OpenID Connect 1.0</div>
      <h1 class="sso-title">Identidad Institucional</h1>
      <p class="sso-subtitle">Universidad de Santiago de Chile · VRIIC</p>
    </div>

    <div class="sso-body">
      <div class="consent-banner">
        <strong>Conexión Institucional Solicitada</strong><br>
        La aplicación <strong>Agente IA (DSpace-CRIS)</strong> solicita verificar su identidad y obtener los siguientes permisos institucionales:
        <div class="scopes-list">
          <span class="scope-pill">✓ openid (identidad)</span>
          <span class="scope-pill">✓ profile (nombre)</span>
          <span class="scope-pill">✓ email (correo @usach.cl)</span>
          <span class="scope-pill">✓ role (RBAC VRIIC)</span>
          <span class="scope-pill">✓ orcid</span>
        </div>
      </div>

      <div class="quick-title">Selección Rápida de Identidad</div>
      <div class="profiles-grid">
        <button type="button" class="profile-btn" onclick="selectUser('curador.vriic@usach.cl', 'Fabián', 'Escobedo', 'Curador_VRIIC', '0000-0002-1825-0097')">
          🏛️
          <strong>Curador VRIIC</strong>
          <span>Fabián Escobedo</span>
        </button>
        <button type="button" class="profile-btn" onclick="selectUser('investigador@usach.cl', 'Juan', 'Pérez', 'Academico', '0000-0001-9876-5432')">
          📋
          <strong>Académico</strong>
          <span>Dr. Juan Pérez</span>
        </button>
        <button type="button" class="profile-btn" onclick="selectUser('admin.vriic@usach.cl', 'María', 'González', 'Admin', '')">
          ⚙️
          <strong>Administrador</strong>
          <span>Dra. María González</span>
        </button>
      </div>

      <form method="GET" action="/api/ms3/auth/sso/authorize" id="ssoForm">
        <input type="hidden" name="redirect_uri" value="{redirect_uri}">
        <input type="hidden" name="state" value="{state or ''}">
        <input type="hidden" name="nonce" value="{nonce or ''}">
        <input type="hidden" name="code_challenge" value="{code_challenge or ''}">

        <div class="form-group">
          <label class="form-label">Correo Electrónico Institucional (@usach.cl)</label>
          <input type="email" id="email" name="email" class="form-input" value="curador.vriic@usach.cl" pattern="^[a-zA-Z0-9._%+-]+@usach\\.cl$" title="Debe ser una cuenta institucional con dominio @usach.cl" required>
        </div>

        <div class="form-row">
          <div class="form-group">
            <label class="form-label">Nombre</label>
            <input type="text" id="name" name="name" class="form-input" value="Fabián" required>
          </div>
          <div class="form-group">
            <label class="form-label">Apellido</label>
            <input type="text" id="last_name" name="last_name" class="form-input" value="Escobedo" required>
          </div>
        </div>

        <div class="form-group">
          <label class="form-label">Rol en el Sistema (RBAC)</label>
          <select id="role" name="role" class="form-select">
            <option value="Curador_VRIIC" selected>Curador VRIIC (Revisión y Aprobación)</option>
            <option value="Academico">Académico / Investigador (Lectura y Consultas)</option>
            <option value="Admin">Administrador DSpace-CRIS (Control Total)</option>
          </select>
        </div>

        <div class="form-group">
          <label class="form-label">Identificador ORCID</label>
          <input type="text" id="orcid" name="orcid" class="form-input" value="0000-0002-1825-0097">
        </div>

        <div class="form-group">
          <p class="form-label">Simulación de desarrollo: no introduzca credenciales institucionales reales.</p>
        </div>

        <button type="submit" class="btn-submit">
          Iniciar Sesión y Autorizar Acceso al Sistema
        </button>

        <a href="{redirect_uri}{'&' if '?' in redirect_uri else '?'}error=access_denied" class="btn-cancel">
          Cancelar y Regresar al Sistema
        </a>
      </form>
    </div>

    <div class="sso-footer">
      Seguridad Institucional · Vicerrectoría de Investigación, Innovación y Creación · USACH
    </div>
  </div>

  <script>
    function selectUser(email, name, lastName, role, orcid) {{
      document.getElementById('email').value = email;
      document.getElementById('name').value = name;
      document.getElementById('last_name').value = lastName;
      document.getElementById('role').value = role;
      document.getElementById('orcid').value = orcid;
      // Auto-submit para flujo fluido con 1 clic
      document.getElementById('ssoForm').submit();
    }}
  </script>
</body>
</html>"""
    return HTMLResponse(content=html_content, status_code=status.HTTP_200_OK)


@router.get("/sso/authorize")
def sso_authorize(
    redirect_uri: str = Query("http://localhost:5173/", description="URI de redirección post-login"),
    state: Optional[str] = Query(None, description="Estado de seguridad anti-CSRF"),
    nonce: Optional[str] = Query(None, description="Nonce OIDC"),
    code_challenge: Optional[str] = Query(None, description="PKCE code_challenge"),
    email: str = Query("curador.vriic@usach.cl", description="Correo del usuario autenticado en SSO"),
    name: str = Query("Fabián", description="Nombre"),
    last_name: str = Query("Escobedo", description="Apellido"),
    role: str = Query("Curador_VRIIC", description="Rol institucional"),
    orcid: Optional[str] = Query(None, description="ORCID del investigador"),
    ms3_oidc_tx: Optional[str] = Cookie(default=None),
):
    """
    Endpoint de autorización del portal interactivo SSO simulado (solo dev/test).
    """
    _require_mock_enabled()
    try:
        redirect_uri = oidc_service.validate_redirect_uri(redirect_uri)
        oidc_service.validate_mock_authorization(
            state, nonce, code_challenge, redirect_uri, ms3_oidc_tx
        )
    except ValueError as ex:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Solicitud inválida")

    clean_email = email.strip().lower()
    if not clean_email.endswith(f"@{auth_config.OIDC_ALLOWED_DOMAIN}"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Acceso denegado: El correo '{clean_email}' no pertenece al dominio institucional (@{auth_config.OIDC_ALLOWED_DOMAIN})."
        )

    auth_code = f"usach_code_{uuid.uuid4().hex}"
    oidc_service.register_auth_code(
        auth_code,
        {
            "email": clean_email,
            "name": name,
            "last_name": last_name,
            "orcid": orcid,
        },
        state=state,
        nonce=nonce,
        code_challenge=code_challenge,
        redirect_uri=redirect_uri,
        tx_binding_id=ms3_oidc_tx,
    )

    sep = "&" if "?" in redirect_uri else "?"
    target_url = f"{redirect_uri}{sep}{urlencode({'code': auth_code, 'state': state})}"

    return RedirectResponse(url=target_url, status_code=status.HTTP_303_SEE_OTHER)


def _verify_user_access_allowed(db: Session, user: User) -> None:
    """
    Verifica si el usuario aprovisionado tiene permiso de acceso al sistema.
    Si es una solicitud nueva (approval_status == 'PENDING'), registra la solicitud y bloquea con HTTP 403.
    Si la solicitud fue rechazada o su acceso revocado, bloquea con HTTP 403.
    """
    app_status = getattr(user, "approval_status", None)
    if app_status == "PENDING":
        try:
            audit_worker.record_action(
                db=db,
                user_id=user.id,
                item_id=None,
                action="Solicitud de Acceso",
                new_value={
                    "email": user.email,
                    "role": user.role.name if user.role else "Academico",
                    "status": "PENDING"
                }
            )
        except Exception as e_aud:
            print(f"[AuthRouter] Advertencia registrando auditoría de solicitud: {e_aud}")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Su solicitud de acceso con correo institucional (@usach.cl) fue registrada con Perfil Académico y está pendiente de aprobación por el Administrador del sistema."
        )
    if app_status == "REJECTED":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Su solicitud de acceso fue rechazada por el Administrador del sistema. Contacte a VRIIC para más información."
        )
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Su acceso al sistema ha sido revocado o desactivado por el Administrador."
        )
    if app_status != "APPROVED":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="El usuario no tiene una aprobación válida para acceder al sistema."
        )


async def _process_oidc_callback(
    code: str,
    state: Optional[str],
    redirect_uri: Optional[str],
    tx_binding_id: Optional[str],
    db: Session,
    response: Response,
) -> TokenResponseDTO:
    """
    Procesa el callback del flujo Authorization Code de OIDC:
    1. Valida y consume (Single-Use) la transacción (state + cookie HttpOnly + redirect_uri).
    2. Intercambia el código por tokens enviando code_verifier (PKCE S256).
    3. Valida criptográficamente el ID Token (JWKS, firma, iss, aud, exp, iat, sub, nonce, azp, email_verified, hd).
    4. Aprovisiona o localiza al usuario en PostgreSQL sin asignación automática de privilegios.
    5. Verifica approval_status == 'APPROVED' e is_active == True y emite JWT interno.
    """
    response.delete_cookie(key=OIDC_TX_COOKIE, path="/")
    response.headers["Cache-Control"] = "no-store"
    try:
        tx = oidc_service.consume_auth_transaction(
            state=state,
            tx_binding_id=tx_binding_id,
            redirect_uri=redirect_uri,
        )
        token_payload = await oidc_service.exchange_code_for_tokens(
            code=code,
            redirect_uri=tx["redirect_uri"],
            code_verifier=tx["code_verifier"],
            state=state,
        )
        id_token = token_payload.get("id_token")
        if not id_token:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="El proveedor OIDC no retornó un id_token válido"
            )

        claims = oidc_service.verify_id_token(id_token, expected_nonce=tx["nonce"])
        user = oidc_service.provision_user_from_claims(db, claims, require_approval_for_new=True)
        user = db.query(User).filter(User.id == user.id).with_for_update().populate_existing().first()
        _verify_user_access_allowed(db, user)
        jwt_token, expires_in = oidc_service.create_session_jwt(user)
        register_session(db, user, jwt_token)
        db.flush()

        audit_worker.record_action(
            db=db,
            user_id=user.id,
            item_id=None,
            action="Inicio de sesión",
            new_value={
                "email": user.email,
                "role": user.role.name if user.role else "Academico",
                "method": "OIDC Institutional Callback"
            }
        )

        user_dto = UserDTO(
            id=user.id,
            name=user.name,
            last_name=user.last_name,
            email=user.email,
            role_name=user.role.name if user.role else "Academico",
            sub=user.sub,
            orcid=user.orcid,
            dspace_person_id=user.dspace_person_id,
            is_active=user.is_active,
            last_login=user.last_login
        )

        return TokenResponseDTO(
            access_token=jwt_token,
            token_type="bearer",
            expires_in=expires_in,
            user=user_dto
        )

    except HTTPException:
        raise
    except ValueError as ex:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Solicitud inválida")
    except Exception as ex:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Fallo en callback OIDC")


@router.get("/callback", response_model=TokenResponseDTO)
async def auth_callback(
    response: Response,
    code: str = Query(..., description="Código de autorización emitido por el IdP"),
    state: Optional[str] = Query(None, description="Estado anti-CSRF retornado"),
    redirect_uri: Optional[str] = Query(None, description="URI de redirección configurada"),
    ms3_oidc_tx: Optional[str] = Cookie(default=None),
    db: Session = Depends(get_db)
):
    return await _process_oidc_callback(code, state, redirect_uri, ms3_oidc_tx, db, response)


@router.post("/callback", response_model=TokenResponseDTO)
async def auth_callback_post(
    payload: OIDCCallbackRequest,
    response: Response,
    ms3_oidc_tx: Optional[str] = Cookie(default=None),
    db: Session = Depends(get_db)
):
    return await _process_oidc_callback(
        payload.code,
        payload.state,
        payload.redirect_uri,
        ms3_oidc_tx,
        db,
        response,
    )


# -----------------------------------------------------------------------------
# 2. AUTENTICACIÓN SIMULADA PARA DESARROLLO Y TESTING (SANDBOX OIDC)
# -----------------------------------------------------------------------------

@router.post("/mock-login", response_model=TokenResponseDTO)
def mock_login(
    payload: MockLoginRequest,
    db: Session = Depends(get_db)
):
    """
    Autenticación institucional simulada (exclusiva para desarrollo/testing con MOCK_OIDC_ENABLED=true).
    """
    _require_mock_enabled()
    simulated_claims = {
        "sub": oidc_service.mock_subject(payload.email),
        "email": payload.email,
        "email_verified": True,
        "name": payload.name,
        "family_name": payload.last_name,
        "orcid": payload.orcid,
        "dspace_person_id": payload.dspace_person_id
    }

    try:
        user = oidc_service.provision_user_from_claims(db, simulated_claims, require_approval_for_new=True)
    except ValueError as ex:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Solicitud inválida")
    user = db.query(User).filter(User.id == user.id).with_for_update().populate_existing().first()
    _verify_user_access_allowed(db, user)
    jwt_token, expires_in = oidc_service.create_session_jwt(user)
    register_session(db, user, jwt_token)
    db.flush()

    # Registro inmutable de auditoría para inicio de sesión
    audit_worker.record_action(
        db=db,
        user_id=user.id,
        item_id=None,
        action="Inicio de sesión",
        new_value={
            "email": user.email,
            "role": user.role.name if user.role else "Academico",
            "method": "SSO USACH (Sandbox)"
        }
    )

    user_dto = UserDTO(
        id=user.id,
        name=user.name,
        last_name=user.last_name,
        email=user.email,
        role_name=user.role.name if user.role else "Academico",
        sub=user.sub,
        orcid=user.orcid,
        dspace_person_id=user.dspace_person_id,
        is_active=user.is_active,
        last_login=user.last_login
    )

    return TokenResponseDTO(
        access_token=jwt_token,
        token_type="bearer",
        expires_in=expires_in,
        user=user_dto
    )


# -----------------------------------------------------------------------------
# 3. PERFIL DE USUARIO Y VALIDACIÓN DE TOKEN (BEARER PROTECTED)
# -----------------------------------------------------------------------------

@router.get("/me", response_model=UserDTO)
def get_authenticated_profile(current_user: User = Depends(require_any_authenticated)):
    """
    Retorna el perfil del usuario autenticado a partir del Bearer JWT Token.
    """
    return UserDTO(
        id=current_user.id,
        name=current_user.name,
        last_name=current_user.last_name,
        email=current_user.email,
        role_name=current_user.role.name if current_user.role else "Academico",
        sub=current_user.sub,
        orcid=current_user.orcid,
        dspace_person_id=current_user.dspace_person_id,
        is_active=current_user.is_active,
        last_login=current_user.last_login
    )


@router.post("/introspect", response_model=TokenIntrospectResponse, dependencies=[Depends(require_introspection_client)])
def introspect_token(payload: TokenIntrospectRequest, db: Session = Depends(get_db)):
    """
    Punto de introspección de tokens para MS4 o Gateway API:
    Verifica si el Bearer token es válido y retorna su identidad, rol y tiempo de expiración.
    """
    try:
        claims = oidc_service.verify_session_jwt(payload.token)
        resolve_session(db, claims)
        return TokenIntrospectResponse(
            active=True,
            user_id=claims.get("sub"),
            email=claims.get("email"),
            name=claims.get("name"),
            role=claims.get("role"),
            orcid=claims.get("orcid"),
            dspace_person_id=claims.get("dspace_person_id"),
            exp=claims.get("exp")
        )
    except (JWTValidationError, HTTPException):
        return TokenIntrospectResponse(active=False)


@router.post("/logout", status_code=204)
def logout(
    user: User = Depends(require_any_authenticated),
    claims: dict = Depends(get_current_claims),
    db: Session = Depends(get_db),
):
    record = db.query(AuthSession).filter(AuthSession.jti == uuid.UUID(claims["jti"])).first()
    record.revoked_at = utcnow()
    db.flush()
    audit_worker.record_action(db=db, user_id=user.id, action="Cierre de sesión")
    return Response(status_code=204)


@router.get("/verify-role", dependencies=[Depends(require_ms4_audit_writer)])
def verify_role(
    user_id: uuid.UUID = Query(...),
    required_role: str = Query(...),
    db: Session = Depends(get_db)
):
    """Verifica si el usuario cuenta con el rol requerido (RBAC: Academico, Curador_VRIIC, Admin)."""
    allowed = audit_worker.verify_permission(db, user_id, required_role)
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Permiso denegado: El usuario no cuenta con el rol '{required_role}'."
        )
    return {"user_id": str(user_id), "role": required_role, "authorized": True}


@router.post("/users", response_model=UserDTO, status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_admin)])
def create_user(
    payload: CreateUserRequest,
    db: Session = Depends(get_db),
    actor: User = Depends(require_admin),
):
    """
    Registra manualmente un usuario en el sistema con su rol respectivo.
    """
    clean_email = payload.email.strip().lower()
    if not clean_email.endswith("@usach.cl"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Acceso denegado: El correo '{clean_email}' debe pertenecer al dominio institucional (@usach.cl)."
        )

    existing = db.query(User).filter(User.email == clean_email).first()
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Ya existe un usuario registrado con el correo '{clean_email}'."
        )

    role_record = db.query(Role).filter(Role.name == payload.role_name).first()
    if not role_record:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Rol '{payload.role_name}' inválido. Roles válidos: 'Admin', 'Curador_VRIIC', 'Academico'."
        )

    new_user = User(
        id_role=role_record.id,
        name=payload.name.strip(),
        last_name=payload.last_name.strip(),
        email=clean_email,
        sub=payload.sub or None,
        orcid=payload.orcid,
        dspace_person_id=payload.dspace_person_id,
        is_active=payload.is_active
    )
    db.add(new_user)
    db.flush()
    db.refresh(new_user)

    # Registro inmutable de auditoría para creación de usuario
    audit_worker.record_action(
        db=db,
        user_id=actor.id,
        item_id=None,
        action="Crear Usuario",
        new_value={
            "email": new_user.email,
            "role": role_record.name,
            "name": f"{new_user.name} {new_user.last_name}",
            "orcid": new_user.orcid
        }
    )

    return UserDTO(
        id=new_user.id,
        name=new_user.name,
        last_name=new_user.last_name,
        email=new_user.email,
        role_name=role_record.name,
        sub=new_user.sub,
        orcid=new_user.orcid,
        dspace_person_id=new_user.dspace_person_id,
        is_active=new_user.is_active,
        last_login=new_user.last_login
    )


@router.get("/users", dependencies=[Depends(require_admin)])
def list_users(db: Session = Depends(get_db)):
    """Lista todos los usuarios registrados (incluyendo solicitudes pendientes) y su rol asignado."""
    users = db.query(User).filter(User.id != uuid.UUID("00000000-0000-4000-8000-000000000001")).all()
    return [
        {
            "id": str(u.id),
            "name": u.name,
            "last_name": u.last_name,
            "email": u.email,
            "role": u.role.name if u.role else None,
            "sub": u.sub,
            "orcid": u.orcid,
            "dspace_person_id": u.dspace_person_id,
            "is_active": u.is_active,
            "approval_status": getattr(u, "approval_status", "APPROVED") or "APPROVED",
            "created_at": u.created_at.isoformat() if getattr(u, "created_at", None) else None,
            "last_login": u.last_login.isoformat() if u.last_login else None
        }
        for u in users
    ]


@router.patch("/users/{user_id}", response_model=UserDTO, dependencies=[Depends(require_admin)])
def update_user(
    user_id: uuid.UUID,
    payload: UpdateUserRequest,
    db: Session = Depends(get_db),
    actor: User = Depends(require_admin),
):
    """Modifica los datos, rol o permisos de un usuario existente en el sistema."""
    if user_id == uuid.UUID("00000000-0000-4000-8000-000000000001"):
        raise HTTPException(403, "Cuenta técnica protegida")
    user = db.query(User).filter(User.id == user_id).with_for_update().first()
    if not user:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")
    previous_identity = identity_snapshot(user)

    prev_role = user.role.name if user.role else None
    prev_state = {"name": user.name, "last_name": user.last_name, "role": prev_role, "orcid": user.orcid, "is_active": user.is_active}

    if payload.name is not None and payload.name.strip():
        user.name = payload.name.strip()
    if payload.last_name is not None:
        user.last_name = payload.last_name.strip()
    if payload.orcid is not None:
        user.orcid = payload.orcid.strip() or None
    if payload.dspace_person_id is not None:
        user.dspace_person_id = payload.dspace_person_id.strip() or None
    if payload.is_active is not None:
        user.is_active = payload.is_active

    if payload.role_name is not None:
        role_record = db.query(Role).filter(Role.name == payload.role_name).first()
        if not role_record:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Rol '{payload.role_name}' inválido. Roles válidos: 'Admin', 'Curador_VRIIC', 'Academico'."
            )
        user.id_role = role_record.id

    if previous_identity != identity_snapshot(user):
        revoke_user_sessions(db, user.id)
    db.flush()
    db.refresh(user)

    new_role = user.role.name if user.role else None
    actor_id = actor.id
    audit_worker.record_action(
        db=db,
        user_id=actor_id,
        item_id=None,
        action="Modificar Usuario",
        previous_value=prev_state,
        new_value={
            "email": user.email,
            "name": user.name,
            "last_name": user.last_name,
            "role": new_role,
            "orcid": user.orcid,
            "is_active": user.is_active
        }
    )

    return UserDTO(
        id=user.id,
        name=user.name,
        last_name=user.last_name,
        email=user.email,
        role_name=new_role or "Academico",
        sub=user.sub,
        orcid=user.orcid,
        dspace_person_id=user.dspace_person_id,
        is_active=user.is_active,
        approval_status=getattr(user, "approval_status", "APPROVED") or "APPROVED",
        last_login=user.last_login
    )


@router.post("/users/{user_id}/approve", response_model=UserDTO, dependencies=[Depends(require_admin)])
def approve_user_request(
    user_id: uuid.UUID,
    payload: Optional[ApproveUserRequest] = None,
    db: Session = Depends(get_db),
    actor: User = Depends(require_admin),
):
    """Aprueba una solicitud de acceso pendiente, activando al usuario en el sistema."""
    if user_id == uuid.UUID("00000000-0000-4000-8000-000000000001"):
        raise HTTPException(403, "Cuenta técnica protegida")
    user = db.query(User).filter(User.id == user_id).with_for_update().first()
    if not user:
        raise HTTPException(status_code=404, detail="Solicitud de usuario no encontrada")
    previous_identity = identity_snapshot(user)

    target_role = (payload.role_name if payload and payload.role_name else None) or (user.role.name if user.role else "Academico")
    role_record = db.query(Role).filter(Role.name == target_role).first()
    if not role_record:
        raise HTTPException(status_code=400, detail=f"Rol '{target_role}' inválido.")

    user.id_role = role_record.id
    user.is_active = True
    user.approval_status = "APPROVED"
    if previous_identity != identity_snapshot(user):
        revoke_user_sessions(db, user.id)
    db.flush()
    db.refresh(user)

    actor_id = actor.id
    audit_worker.record_action(
        db=db,
        user_id=actor_id,
        item_id=None,
        action="Aprobar Solicitud de Acceso",
        new_value={
            "email": user.email,
            "role": role_record.name,
            "status": "APPROVED"
        }
    )

    return UserDTO(
        id=user.id,
        name=user.name,
        last_name=user.last_name,
        email=user.email,
        role_name=role_record.name,
        sub=user.sub,
        orcid=user.orcid,
        dspace_person_id=user.dspace_person_id,
        is_active=user.is_active,
        approval_status=user.approval_status,
        last_login=user.last_login
    )


@router.post("/users/{user_id}/reject", dependencies=[Depends(require_admin)])
def reject_user_request(
    user_id: uuid.UUID,
    payload: Optional[dict] = None,
    db: Session = Depends(get_db),
    actor: User = Depends(require_admin),
):
    """Rechaza una solicitud de acceso pendiente."""
    if user_id == uuid.UUID("00000000-0000-4000-8000-000000000001"):
        raise HTTPException(403, "Cuenta técnica protegida")
    user = db.query(User).filter(User.id == user_id).with_for_update().first()
    if not user:
        raise HTTPException(status_code=404, detail="Solicitud de usuario no encontrada")
    previous_identity = identity_snapshot(user)

    user.is_active = False
    user.approval_status = "REJECTED"
    if previous_identity != identity_snapshot(user):
        revoke_user_sessions(db, user.id)
    db.flush()
    db.refresh(user)

    actor_id = actor.id
    audit_worker.record_action(
        db=db,
        user_id=actor_id,
        item_id=None,
        action="Rechazar Solicitud de Acceso",
        new_value={"email": user.email, "status": "REJECTED"},
        rejection_reason=(payload or {}).get("reason") or "Solicitud rechazada por el Administrador"
    )

    return {"id": str(user.id), "email": user.email, "approval_status": "REJECTED"}


@router.patch("/users/{user_id}/status", dependencies=[Depends(require_admin)])
def toggle_user_status(
    user_id: uuid.UUID,
    is_active: bool = Query(..., description="Estado de activación del usuario"),
    db: Session = Depends(get_db),
    actor: User = Depends(require_admin),
):
    """Activa o revoca el acceso de un usuario en el sistema."""
    if user_id == uuid.UUID("00000000-0000-4000-8000-000000000001"):
        raise HTTPException(403, "Cuenta técnica protegida")
    user = db.query(User).filter(User.id == user_id).with_for_update().first()
    if not user:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")
    previous_identity = identity_snapshot(user)
    user.is_active = is_active
    if previous_identity != identity_snapshot(user):
        revoke_user_sessions(db, user.id)
    db.flush()
    db.refresh(user)

    audit_worker.record_action(
        db=db,
        user_id=actor.id,
        item_id=None,
        action="Modificar Estado Usuario",
        new_value={
            "email": user.email,
            "is_active": user.is_active,
            "status": "Activo" if user.is_active else "Revocado"
        }
    )

    return {
        "id": str(user.id),
        "email": user.email,
        "is_active": user.is_active,
        "status": "Activo" if user.is_active else "Revocado"
    }
