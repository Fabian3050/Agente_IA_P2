import hmac
import hashlib
import base64
import json
import secrets
import time
import uuid
import logging
from datetime import datetime
from typing import Dict, Any, Optional, Tuple, List
from urllib.parse import urlencode, urlsplit

import httpx
import jwt
from jwt import PyJWKClient
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy.orm import Session

from config import auth_config
from models import User, Role

logger = logging.getLogger(__name__)

OIDC_TX_TTL_SECONDS = 300  # 5 minutos
OIDC_DISCOVERY_TTL_SECONDS = 3600  # 1 hora
MOCK_RSA_KID = "ms3-mock-rsa-key"


def _b64url_encode(data: bytes) -> str:
    """Codifica bytes a Base64 URL-safe sin relleno '=' (RFC 7515)."""
    return base64.urlsafe_b64encode(data).decode("utf-8").rstrip("=")


def _b64url_decode(s: str) -> bytes:
    """Decodifica cadena Base64 URL-safe agregando el relleno necesario."""
    pad = 4 - (len(s) % 4)
    if pad != 4:
        s += "=" * pad
    return base64.urlsafe_b64decode(s)


class OIDCService:
    """
    Servicio de Autenticación OpenID Connect (OIDC) y OAuth 2.0 para MS3.
    Implementa:
    - Generación y verificación criptográfica de tokens JWT de sesión (HS256).
    - Flujo Authorization Code + PKCE (S256) + state + nonce con correlación por cookie HttpOnly.
    - Validación criptográfica de ID Tokens mediante PyJWT + OIDC Discovery / JWKS.
    - Validación estricta de dominio institucional (@usach.cl, email_verified, hd) y sub estable.
    - Provisión Just-in-Time (JIT) con aprobación administrativa obligatoria para nuevos usuarios.
    """

    def __init__(self):
        self.issuer_url = auth_config.OIDC_ISSUER_URL.strip()
        self.client_id = auth_config.OIDC_CLIENT_ID
        self.client_secret = auth_config.OIDC_CLIENT_SECRET
        self.redirect_uri = auth_config.OIDC_REDIRECT_URI.strip()
        self.scopes = auth_config.OIDC_SCOPES
        self.jwt_secret = auth_config.JWT_SECRET_KEY.encode("utf-8")
        self.jwt_expiry_seconds = auth_config.JWT_EXPIRATION_MINUTES * 60

        # Almacén temporal en memoria (TTL 5 min) para transacciones OIDC y códigos simulados
        self._auth_transactions: Dict[str, Dict[str, Any]] = {}
        self._pending_auth_codes: Dict[str, Dict[str, Any]] = {}

        # Caché de descubrimiento OIDC y clientes JWKS por jwks_uri
        self._discovery_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        self._jwk_clients: Dict[str, PyJWKClient] = {}

        # Par de claves RSA efímero exclusivo para entorno desarrollo/pruebas con MOCK_OIDC_ENABLED=true
        self._mock_private_key = None
        self._mock_public_key = None

    def _ensure_mock_rsa_keys(self) -> None:
        if self._mock_private_key is None:
            self._mock_private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            self._mock_public_key = self._mock_private_key.public_key()

    # -------------------------------------------------------------------------
    # 0. VALIDACIÓN DE REDIRECT URI Y TRANSACCIONES (STATE, NONCE, PKCE S256)
    # -------------------------------------------------------------------------
    def validate_redirect_uri(self, redirect_uri: Optional[str]) -> str:
        """
        Valida coincidencia exacta de redirect_uri contra la lista autorizada en configuración.
        Rechaza URIs desconocidas o arbitrarias.
        """
        allowed = auth_config.get_allowed_redirect_uris()
        candidate = (redirect_uri or self.redirect_uri).strip()
        if candidate not in allowed:
            raise ValueError(f"URI de redirección no autorizada: '{candidate}'.")
        parsed = urlsplit(candidate)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.fragment or parsed.username or parsed.password:
            raise ValueError("La URI de redirección configurada no es una URL válida.")
        return candidate

    def create_auth_transaction(self, redirect_uri: Optional[str] = None) -> Dict[str, Any]:
        """
        Crea una transacción OIDC criptográficamente segura con state, nonce, PKCE (S256)
        y token de correlación para cookie HttpOnly (TTL 5 minutos).
        """
        validated_redirect = self.validate_redirect_uri(redirect_uri)
        # Evitar acumular transacciones abandonadas (el almacén es temporal).
        now = time.time()
        for key, tx in list(self._auth_transactions.items()):
            if now - tx["created_at"] > OIDC_TX_TTL_SECONDS:
                self._auth_transactions.pop(key, None)
        for key, tx in list(self._pending_auth_codes.items()):
            if now - tx["created_at"] > OIDC_TX_TTL_SECONDS:
                self._pending_auth_codes.pop(key, None)
        state = secrets.token_urlsafe(32)
        nonce = secrets.token_urlsafe(32)
        code_verifier = secrets.token_urlsafe(64)
        tx_binding_id = secrets.token_urlsafe(32)
        code_challenge = _b64url_encode(hashlib.sha256(code_verifier.encode("ascii")).digest())

        self._auth_transactions[state] = {
            "nonce": nonce,
            "code_verifier": code_verifier,
            "redirect_uri": validated_redirect,
            "tx_binding_id": tx_binding_id,
            "created_at": time.time(),
        }

        return {
            "state": state,
            "nonce": nonce,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "tx_binding_id": tx_binding_id,
            "redirect_uri": validated_redirect,
        }

    def consume_auth_transaction(
        self,
        state: Optional[str],
        tx_binding_id: Optional[str],
        redirect_uri: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Valida y consume (Single-Use) la transacción OIDC verificando state, cookie de correlación,
        expiración (5 min) y coincidencia exacta de redirect_uri.
        """
        if not state:
            raise ValueError("Parámetro 'state' ausente en callback OIDC.")

        tx = self._auth_transactions.pop(state, None)
        if not tx:
            raise ValueError("Transacción OIDC inválida, desconocida o ya utilizada ('state').")

        if time.time() - tx.get("created_at", 0) > OIDC_TX_TTL_SECONDS:
            raise ValueError("La transacción OIDC ha expirado.")

        expected_binding = tx.get("tx_binding_id", "")
        if not tx_binding_id or not hmac.compare_digest(tx_binding_id, expected_binding):
            raise ValueError("Fallo de correlación de navegador para la transacción OIDC.")

        if redirect_uri is not None:
            validated_req_redir = self.validate_redirect_uri(redirect_uri)
            if validated_req_redir != tx["redirect_uri"]:
                raise ValueError("La URI de redirección no coincide con la transacción original.")

        return tx

    # -------------------------------------------------------------------------
    # CÓDIGOS DE AUTORIZACIÓN SIMULADOS (SOLO ENTORNO DEV/TEST AUTORIZADO)
    # -------------------------------------------------------------------------
    def validate_mock_authorization(
        self, state: Optional[str], nonce: Optional[str], code_challenge: Optional[str],
        redirect_uri: Optional[str], tx_binding_id: Optional[str],
    ) -> Dict[str, Any]:
        """Verifica una solicitud sandbox contra la transacción creada por MS3."""
        if not auth_config.is_mock_allowed:
            raise ValueError("La autenticación simulada está deshabilitada.")
        tx = self._auth_transactions.get(state) if state else None
        if not tx or time.time() - tx["created_at"] > OIDC_TX_TTL_SECONDS:
            raise ValueError("Transacción OIDC simulada desconocida o expirada.")
        expected_challenge = _b64url_encode(hashlib.sha256(tx["code_verifier"].encode("ascii")).digest())
        if not (
            tx_binding_id and hmac.compare_digest(tx_binding_id, tx["tx_binding_id"])
            and nonce and hmac.compare_digest(nonce, tx["nonce"])
            and code_challenge and hmac.compare_digest(code_challenge, expected_challenge)
            and redirect_uri and self.validate_redirect_uri(redirect_uri) == tx["redirect_uri"]
        ):
            raise ValueError("La solicitud simulada no coincide con la transacción OIDC original.")
        return tx

    def register_auth_code(
        self,
        code: str,
        user_info: Dict[str, Any],
        state: Optional[str] = None,
        nonce: Optional[str] = None,
        code_challenge: Optional[str] = None,
        redirect_uri: Optional[str] = None,
        tx_binding_id: Optional[str] = None,
    ) -> None:
        """Registra un código de autorización temporal emitido por el portal SSO simulado."""
        if not auth_config.is_mock_allowed:
            raise PermissionError("Los códigos de autorización simulados están deshabilitados.")
        self.validate_mock_authorization(state, nonce, code_challenge, redirect_uri, tx_binding_id)
        self._pending_auth_codes[code] = {
            **user_info,
            "state": state,
            "nonce": nonce,
            "code_challenge": code_challenge,
            "redirect_uri": redirect_uri,
            "created_at": time.time(),
        }

    def consume_auth_code(
        self,
        code: str,
        expected_state: Optional[str] = None,
        code_verifier: Optional[str] = None,
        redirect_uri: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Consume (valida y elimina) un código temporal de autorización (Single-Use RFC 6749)."""
        if not auth_config.is_mock_allowed:
            return None
        data = self._pending_auth_codes.pop(code, None)
        if not data:
            return None
        if time.time() - data.get("created_at", 0) > OIDC_TX_TTL_SECONDS:
            return None
        if not expected_state or data.get("state") != expected_state:
            return None
        if not redirect_uri or data.get("redirect_uri") != redirect_uri:
            return None
        if not data.get("code_challenge") or not code_verifier or not data.get("nonce"):
            return None
        computed = _b64url_encode(hashlib.sha256(code_verifier.encode("ascii")).digest())
        if not hmac.compare_digest(computed, data["code_challenge"]):
            return None
        return data

    # -------------------------------------------------------------------------
    # 1. GENERACIÓN Y VALIDACIÓN DE JWT DE SESIÓN INTERNA (RFC 7519 / HS256)
    # -------------------------------------------------------------------------
    def create_session_jwt(self, user: User) -> Tuple[str, int]:
        """
        Genera un token JWT firmado para la sesión de usuario autenticado.
        El rol proviene exclusivamente de la base de datos institucional.
        """
        now = int(time.time())
        exp = now + self.jwt_expiry_seconds

        header = {"alg": auth_config.JWT_ALGORITHM, "typ": "JWT"}
        role_name = user.role.name if user.role else "Academico"

        payload = {
            "sub": str(user.id),
            "email": user.email,
            "name": f"{user.name} {user.last_name}".strip(),
            "role": role_name,
            "orcid": user.orcid,
            "dspace_person_id": user.dspace_person_id,
            "iss": "agente-ia-ms3-auth",
            "iat": now,
            "exp": exp,
        }

        h_b64 = _b64url_encode(json.dumps(header, separators=(",", ":")).encode("utf-8"))
        p_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        signing_input = f"{h_b64}.{p_b64}".encode("utf-8")

        signature = hmac.new(self.jwt_secret, signing_input, hashlib.sha256).digest()
        sig_b64 = _b64url_encode(signature)
        return f"{h_b64}.{p_b64}.{sig_b64}", self.jwt_expiry_seconds

    def verify_session_jwt(self, token: str) -> Dict[str, Any]:
        """Valida la firma criptográfica y expiración de un token JWT Bearer interno."""
        parts = token.strip().split(".")
        if len(parts) != 3:
            raise ValueError("Token JWT malformado: debe tener 3 segmentos")

        h_b64, p_b64, sig_b64 = parts
        signing_input = f"{h_b64}.{p_b64}".encode("utf-8")
        expected_sig = hmac.new(self.jwt_secret, signing_input, hashlib.sha256).digest()
        provided_sig = _b64url_decode(sig_b64)

        if not hmac.compare_digest(expected_sig, provided_sig):
            raise ValueError("Firma del token JWT inválida")

        claims = json.loads(_b64url_decode(p_b64).decode("utf-8"))
        exp = claims.get("exp")
        if exp and int(time.time()) > int(exp):
            raise ValueError("Token JWT expirado")
        return claims

    # -------------------------------------------------------------------------
    # 2. OIDC DISCOVERY, URL DE AUTORIZACIÓN, INTERCAMBIO Y VALIDACIÓN ID TOKEN
    # -------------------------------------------------------------------------
    @staticmethod
    def _require_https_url(url: Any, name: str) -> str:
        if not isinstance(url, str):
            raise ValueError(f"Configuración OIDC inválida: falta '{name}'.")
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
            raise ValueError(f"Configuración OIDC inválida: '{name}' debe ser una URL HTTPS confiable.")
        return url

    def _validate_discovery(self, doc: Dict[str, Any]) -> Dict[str, Any]:
        """No confiar en un issuer distinto del configurado ni en endpoints sin HTTPS."""
        self._require_https_url(self.issuer_url, "issuer")
        if not isinstance(doc, dict) or urlsplit(self.issuer_url).query or doc.get("issuer") != self.issuer_url:
            raise ValueError("El issuer del documento de descubrimiento no coincide con el proveedor configurado.")
        for endpoint in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
            self._require_https_url(doc.get(endpoint), endpoint)
        return doc

    def get_oidc_discovery(self) -> Dict[str, Any]:
        """
        Obtiene y cachea el documento de descubrimiento OIDC del proveedor confiable configurado.
        """
        cached = self._discovery_cache.get(self.issuer_url)
        if cached and (time.time() - cached[0] < OIDC_DISCOVERY_TTL_SECONDS):
            return self._validate_discovery(cached[1])

        self._require_https_url(self.issuer_url, "issuer")
        discovery_url = f"{self.issuer_url.rstrip('/')}/.well-known/openid-configuration"
        with httpx.Client(timeout=10.0) as client:
            resp = client.get(discovery_url)
            if resp.status_code != 200:
                raise ValueError(
                    f"No se pudo obtener configuración OIDC de descubrimiento en {discovery_url} (HTTP {resp.status_code})."
                )
            doc = self._validate_discovery(resp.json())

        self._discovery_cache[self.issuer_url] = (time.time(), doc)
        return doc

    def get_authorization_url(
        self,
        state: Optional[str] = None,
        redirect_uri: Optional[str] = None,
        nonce: Optional[str] = None,
        code_challenge: Optional[str] = None,
        code_challenge_method: str = "S256",
    ) -> str:
        """
        Construye la URL de redirección hacia el Authorization Endpoint del IdP institucional,
        incluyendo state, nonce y PKCE (S256) y validando estrictamente redirect_uri.
        """
        redir = self.validate_redirect_uri(redirect_uri)
        st = state or secrets.token_urlsafe(32)
        nc = nonce or secrets.token_urlsafe(32)

        params: Dict[str, str] = {
            "client_id": self.client_id,
            "response_type": "code",
            "scope": self.scopes,
            "redirect_uri": redir,
            "state": st,
            "nonce": nc,
        }
        if code_challenge:
            params["code_challenge"] = code_challenge
            params["code_challenge_method"] = code_challenge_method

        if auth_config.is_mock_allowed:
            # El portal sandbox y sus formularios utilizan el mismo origen del frontend.
            origin = urlsplit(redir)
            return f"{origin.scheme}://{origin.netloc}/api/ms3/auth/sso/login?{urlencode(params)}"

        auth_endpoint = self.get_oidc_discovery()["authorization_endpoint"]
        if self.issuer_url == "https://accounts.google.com":
            params["access_type"] = "offline"
            params["prompt"] = "select_account"
            params["hd"] = auth_config.OIDC_ALLOWED_DOMAIN
        separator = "&" if "?" in auth_endpoint else "?"
        return f"{auth_endpoint}{separator}{urlencode(params)}"

    def _issue_mock_id_token(self, user_info: Dict[str, Any], nonce: Optional[str]) -> str:
        """Emite un ID Token firmado con la clave RSA efímera local (solo en dev/test con mock habilitado)."""
        self._ensure_mock_rsa_keys()
        now = int(time.time())
        email = user_info["email"].strip().lower()
        name = user_info.get("name", "Usuario")
        last_name = user_info.get("last_name", "Institucional")

        payload: Dict[str, Any] = {
            "sub": self.mock_subject(email),
            "email": email,
            "email_verified": True,
            "hd": auth_config.OIDC_ALLOWED_DOMAIN,
            "given_name": name,
            "family_name": last_name,
            "name": f"{name} {last_name}".strip(),
            "iss": self.issuer_url,
            "aud": self.client_id,
            "azp": self.client_id,
            "iat": now,
            "exp": now + 300,
        }
        if nonce:
            payload["nonce"] = nonce
        if user_info.get("orcid"):
            payload["orcid"] = user_info["orcid"]
        if user_info.get("dspace_person_id"):
            payload["dspace_person_id"] = user_info["dspace_person_id"]

        return jwt.encode(
            payload,
            self._mock_private_key,
            algorithm="RS256",
            headers={"kid": MOCK_RSA_KID},
        )

    async def exchange_code_for_tokens(
        self,
        code: str,
        redirect_uri: Optional[str] = None,
        code_verifier: Optional[str] = None,
        state: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Intercambia el código de autorización temporal por tokens en el Token Endpoint del IdP.
        En producción solo realiza intercambio real con el proveedor institucional.
        En desarrollo/pruebas con MOCK_OIDC_ENABLED=true exige un código previamente emitido por el servidor,
        no expirado, de un solo uso y vinculado a la transacción.
        """
        redir = self.validate_redirect_uri(redirect_uri)

        if auth_config.is_mock_allowed:
            pending_user = self.consume_auth_code(
                code,
                expected_state=state,
                code_verifier=code_verifier,
                redirect_uri=redir,
            )
            if not pending_user:
                raise ValueError("Código de autorización simulado inválido, expirado o con PKCE/state incorrecto.")
            mock_id_token = self._issue_mock_id_token(pending_user, nonce=pending_user.get("nonce"))
            return {
                "access_token": f"usach_idp_access_token_{secrets.token_hex(12)}",
                "token_type": "Bearer",
                "expires_in": 300,
                "id_token": mock_id_token,
            }

        # El sandbox nunca cae en la rama real, ni la rama real en el sandbox.
        if not code_verifier:
            raise ValueError("Falta el verificador PKCE de la transacción OIDC.")
        token_endpoint = self.get_oidc_discovery()["token_endpoint"]

        data = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redir,
            "client_id": self.client_id,
            "client_secret": self.client_secret,
        }
        if code_verifier:
            data["code_verifier"] = code_verifier

        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(token_endpoint, data=data)
            if resp.status_code != 200:
                logger.error(f"Error intercambiando código OIDC: {resp.text}")
                raise ValueError(f"Fallo en token endpoint de IdP (HTTP {resp.status_code}): {resp.text}")
            return resp.json()

    def verify_id_token(
        self,
        id_token: str,
        expected_nonce: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Valida criptográficamente el ID Token OIDC usando PyJWT y JWKS del proveedor confiable:
        - Firma criptográfica contra JWKS obtenido por descubrimiento OIDC.
        - Algoritmo autorizado (asímétrico, rechazando 'none' o 'HS*').
        - Claims: iss, aud, exp, iat, sub, nonce, azp, email_verified, email (@usach.cl) y hd.
        """
        if not id_token or not isinstance(id_token, str):
            raise ValueError("ID Token OIDC ausente o inválido.")

        try:
            unverified_header = jwt.get_unverified_header(id_token)
        except jwt.PyJWTError as exc:
            raise ValueError(f"Cabecera del ID Token inválida: {exc}") from exc

        alg = unverified_header.get("alg")
        asymmetric_algs = {"RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA"}
        if not isinstance(alg, str) or alg not in asymmetric_algs:
            raise ValueError(f"Algoritmo de firma de ID Token no autorizado: '{alg}'.")

        kid = unverified_header.get("kid")

        if auth_config.is_mock_allowed:
            if kid != MOCK_RSA_KID or self._mock_public_key is None:
                raise ValueError("El ID Token no pertenece al proveedor simulado de esta instancia.")
            signing_key = self._mock_public_key
            trusted_issuer = self.issuer_url
            allowed_algs = ["RS256"]
        else:
            discovery = self.get_oidc_discovery()
            jwks_uri = discovery.get("jwks_uri")
            if not jwks_uri:
                raise ValueError("El documento de descubrimiento OIDC no expone 'jwks_uri'.")
            trusted_issuer = self.issuer_url
            supported_algs = discovery.get("id_token_signing_alg_values_supported") or ["RS256"]
            allowed_algs = [a for a in supported_algs if isinstance(a, str) and a in asymmetric_algs]
            if not allowed_algs or alg not in allowed_algs:
                raise ValueError("El algoritmo de firma no está autorizado por el proveedor OIDC.")

            jwk_client = self._jwk_clients.get(jwks_uri)
            if jwk_client is None:
                jwk_client = PyJWKClient(jwks_uri)
                self._jwk_clients[jwks_uri] = jwk_client

            try:
                signing_key = jwk_client.get_signing_key_from_jwt(id_token).key
            except Exception as exc:
                raise ValueError(f"No se pudo obtener la clave pública JWKS para verificar el ID Token: {exc}") from exc

        try:
            claims = jwt.decode(
                id_token,
                signing_key,
                algorithms=allowed_algs,
                audience=self.client_id,
                issuer=trusted_issuer,
                leeway=30,
                options={"require": ["exp", "iat", "sub", "iss", "aud"]},
            )
        except jwt.PyJWTError as exc:
            raise ValueError(f"ID Token OIDC inválido: {exc}") from exc

        # Validaciones adicionales exigidas por OIDC Core / Google Workspace / SEG-02.3 & SEG-02.6
        sub = str(claims.get("sub") or "").strip()
        if not sub:
            raise ValueError("ID Token sin identificador 'sub' válido.")

        iat = claims.get("iat")
        if not isinstance(iat, (int, float)) or int(iat) > int(time.time()) + 60:
            raise ValueError("Claim 'iat' del ID Token inválida o futura.")

        audience = claims.get("aud")
        audiences = audience if isinstance(audience, list) else [audience]
        # El sistema solo tiene un cliente registrado; no se confía en audiencias adicionales.
        if not audiences or any(aud != self.client_id for aud in audiences):
            raise ValueError("El ID Token contiene audiencias no autorizadas.")
        if ("azp" in claims or len(audiences) > 1) and claims.get("azp") != self.client_id:
            raise ValueError("Claim 'azp' no corresponde al cliente OIDC registrado.")

        if expected_nonce is not None:
            token_nonce = claims.get("nonce")
            if not token_nonce or not hmac.compare_digest(str(token_nonce), expected_nonce):
                raise ValueError("Claim 'nonce' del ID Token no coincide con la transacción original.")

        if claims.get("email_verified") is not True:
            raise ValueError("El correo electrónico institucional no está verificado (email_verified != true).")

        email = str(claims.get("email") or "").strip().lower()
        allowed_domain = auth_config.OIDC_ALLOWED_DOMAIN
        if not email.endswith(f"@{allowed_domain}"):
            raise ValueError(f"Acceso denegado: El correo '{email}' no pertenece al dominio institucional (@{allowed_domain}).")

        if self.issuer_url == "https://accounts.google.com" or "hd" in claims:
            if claims.get("hd") != allowed_domain:
                raise ValueError(f"Acceso denegado: Dominio alojado 'hd' inválido (se requiere '{allowed_domain}').")

        return claims

    # -------------------------------------------------------------------------
    # 3. PROVISIÓN DE USUARIOS JUST-IN-TIME (JIT) SIN ESCALACIÓN DE ROLES
    # -------------------------------------------------------------------------
    @staticmethod
    def mock_subject(email: str) -> str:
        """Sujeto de prueba estable, separado de las identidades del proveedor."""
        return f"usach-mock-{uuid.uuid5(uuid.NAMESPACE_DNS, email.strip().lower())}"

    @classmethod
    def _is_legacy_subject(cls, sub: str, email: str) -> bool:
        """Solo los valores provisionales exactos emitidos por versiones anteriores son migrables."""
        return sub in {
            f"usach-seed-{email}",
            f"usach-sso-{email}",
            f"usach-sso-{uuid.uuid5(uuid.NAMESPACE_DNS, email)}",
            cls.mock_subject(email),
        }

    def provision_user_from_claims(
        self,
        db: Session,
        claims: Dict[str, Any],
        require_approval_for_new: bool = True,
    ) -> User:
        """
        Localiza o aprovisiona el usuario en la BD de MS3 utilizando las claims OIDC validadas.
        - Nunca asigna roles desde claims ni desde el correo electrónico.
        - Todo usuario nuevo se registra como 'Academico', is_active=False, approval_status='PENDING'.
        - Verifica integridad de 'sub' para impedir vinculación de otra identidad externa a una cuenta existente.
        """
        email = claims.get("email")
        if not email or not isinstance(email, str):
            raise ValueError("Las claims OIDC deben incluir un 'email' válido.")

        email = email.lower().strip()
        allowed_domain = auth_config.OIDC_ALLOWED_DOMAIN
        if not email.endswith(f"@{allowed_domain}"):
            raise ValueError(f"Acceso denegado: El correo '{email}' no pertenece al dominio institucional (@{allowed_domain}).")

        if claims.get("email_verified") is not True:
            raise ValueError("Acceso denegado: El correo electrónico no ha sido verificado por el proveedor OIDC.")

        sub = str(claims.get("sub") or "").strip()
        if not sub:
            raise ValueError("Las claims OIDC deben incluir un 'sub' válido y no vacío.")

        name = claims.get("given_name") or claims.get("name") or "Usuario"
        last_name = claims.get("family_name") or "Institucional"
        orcid = claims.get("orcid")
        dspace_person_id = claims.get("dspace_person_id")

        # Buscar primero por sub estable, luego por email
        user_by_sub = db.query(User).filter(User.sub == sub).first()
        user_by_email = db.query(User).filter(User.email == email).first()

        if user_by_sub and user_by_email and user_by_sub.id != user_by_email.id:
            raise ValueError(
                "Identidad externa inconsistente: conflicto entre 'sub' y correo electrónico. Solicite revisión administrativa."
            )

        user = user_by_sub or user_by_email

        if not user:
            # Todo usuario nuevo se registra como Académico pendiente de aprobación administrativa
            role_record = db.query(Role).filter(Role.name == "Academico").first()
            if not role_record:
                role_record = Role(name="Academico", description="Investigador o académico de la Universidad de Santiago de Chile.")
                db.add(role_record)
                db.commit()
                db.refresh(role_record)

            user = User(
                id_role=role_record.id,
                name=name,
                last_name=last_name,
                email=email,
                sub=sub,
                orcid=orcid,
                dspace_person_id=dspace_person_id,
                is_active=False,
                approval_status="PENDING",
                created_at=datetime.utcnow(),
                last_login=None,
            )
            db.add(user)
        else:
            # Verificar que no se vincule una identidad externa distinta a una cuenta ya vinculada
            existing_sub = (user.sub or "").strip()
            provisional = self._is_legacy_subject(existing_sub, email)
            if existing_sub and not provisional and existing_sub != sub:
                raise ValueError(
                    "Identidad externa inconsistente: la cuenta ya se encuentra vinculada a otro identificador 'sub'. Solicite revisión administrativa."
                )

            if user.email.lower().strip() != email:
                raise ValueError(
                    "Identidad externa inconsistente: el correo del proveedor OIDC no coincide con la cuenta vinculada."
                )

            # Vinculación inicial controlada para usuarios sembrados o sin sub previo
            if not existing_sub or provisional:
                user.sub = sub

            if user.is_active and getattr(user, "approval_status", "APPROVED") == "APPROVED":
                user.last_login = datetime.utcnow()

            if orcid and not user.orcid:
                user.orcid = orcid
            if dspace_person_id and not user.dspace_person_id:
                user.dspace_person_id = dspace_person_id

        db.commit()
        db.refresh(user)
        return user


oidc_service = OIDCService()
