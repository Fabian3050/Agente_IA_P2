import os
from typing import List
from pydantic_settings import BaseSettings


class AuthConfig(BaseSettings):
    # Entorno de ejecución: development | testing | production
    APP_ENV: str = os.getenv("APP_ENV", "development").strip().lower()

    # Parámetros OIDC / OAuth 2.0 Institucional (USACH SSO / Google Workspace)
    OIDC_ISSUER_URL: str = os.getenv("OIDC_ISSUER_URL", "https://sso.usach.cl")
    OIDC_CLIENT_ID: str = os.getenv("OIDC_CLIENT_ID", "agente-ia-dspace-cris")
    OIDC_CLIENT_SECRET: str = os.getenv("OIDC_CLIENT_SECRET", "usach-oidc-secret-token")
    OIDC_REDIRECT_URI: str = os.getenv("OIDC_REDIRECT_URI", "http://localhost:5173/")
    OIDC_ALLOWED_REDIRECT_URIS: str = os.getenv("OIDC_ALLOWED_REDIRECT_URIS", "")
    OIDC_SCOPES: str = os.getenv("OIDC_SCOPES", "openid profile email")
    OIDC_ALLOWED_DOMAIN: str = os.getenv("OIDC_ALLOWED_DOMAIN", "usach.cl").strip().lower()

    # Tokens JWT de sesión interna
    JWT_SECRET_KEY: str = os.getenv("JWT_SECRET_KEY", "agente-ia-vriic-usach-jwt-secret-key-2026-v3")
    JWT_ALGORITHM: str = os.getenv("JWT_ALGORITHM", "HS256")
    JWT_EXPIRATION_MINUTES: int = int(os.getenv("JWT_EXPIRATION_MINUTES", "60"))

    # Modo Mock/Sandbox deshabilitado por defecto (solo permitido en development/testing)
    MOCK_OIDC_ENABLED: bool = os.getenv("MOCK_OIDC_ENABLED", "false").lower() in ("true", "1", "yes")

    @property
    def is_production(self) -> bool:
        return self.APP_ENV in ("production", "prod")

    @property
    def is_dev_or_test(self) -> bool:
        return self.APP_ENV in ("development", "dev", "testing", "test")

    @property
    def is_mock_allowed(self) -> bool:
        return self.is_dev_or_test and self.MOCK_OIDC_ENABLED

    def get_allowed_redirect_uris(self) -> List[str]:
        if self.OIDC_ALLOWED_REDIRECT_URIS.strip():
            return [u.strip() for u in self.OIDC_ALLOWED_REDIRECT_URIS.split(",") if u.strip()]
        return [self.OIDC_REDIRECT_URI.strip()]

    def validate_startup_security(self) -> None:
        if self.is_production and self.MOCK_OIDC_ENABLED:
            raise RuntimeError(
                "Error de configuración de seguridad: MOCK_OIDC_ENABLED=true no está permitido en producción (APP_ENV=production)."
            )

    class Config:
        env_file = ".env"
        extra = "allow"


auth_config = AuthConfig()
