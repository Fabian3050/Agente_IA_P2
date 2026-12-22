import uuid
import os
import json
import logging
from sqlalchemy.orm import Session

from config import auth_config
from models import Role, User

logger = logging.getLogger(__name__)


def seed_roles(db: Session) -> int:
    """Siembra los 3 roles formales de RBAC en MS3 si no existen."""
    roles_data = [
        ("Admin", "Administrador de la plataforma y gobierno de datos."),
        ("Curador_VRIIC", "Curador autorizado de la Vicerrectoría de Investigación, Innovación y Creación."),
        ("Academico", "Investigador o académico de la Universidad de Santiago de Chile."),
    ]
    created = 0
    for name, desc in roles_data:
        r = db.query(Role).filter(Role.name == name).first()
        if not r:
            db.add(Role(name=name, description=desc))
            created += 1
    db.commit()
    return created


def seed_initial_users(db: Session) -> int:
    """
    Inicializa usuarios de forma idempotente sin sobrescribir roles existentes:
    - En producción: solo crea usuarios configurados explícitamente (INITIAL_ADMIN_EMAIL,
      INITIAL_USERS_FILE, INITIAL_USERS_JSON). Nunca crea cuentas predeterminadas.
    - En desarrollo/testing: solo con mock habilitado crea usuarios representativos de prueba.
    - Nunca modifica el rol ni los permisos de un usuario ya existente al reiniciar MS3.
    """
    roles_map = {r.name: r for r in db.query(Role).all()}
    if not roles_map:
        seed_roles(db)
        roles_map = {r.name: r for r in db.query(Role).all()}

    system_id = uuid.UUID("00000000-0000-4000-8000-000000000001")
    if not db.query(User).filter(User.id == system_id).first():
        db.add(User(id=system_id, id_role=roles_map["Academico"].id, name="Agente", last_name="Automático",
                    email="system@invalid.example", is_active=False, approval_status="REJECTED"))
        db.commit()
    users_to_seed = []

    # Opción A: Archivo JSON montado (ej. /app/config/initial_users.json)
    json_path = os.getenv("INITIAL_USERS_FILE", "")
    if json_path and os.path.exists(json_path):
        try:
            with open(json_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, list):
                    users_to_seed.extend(data)
        except Exception as e:
            logger.warning(f"[MS3] Error leyendo INITIAL_USERS_FILE: {e}")

    # Opción B: JSON serializado en variable de entorno
    json_env = os.getenv("INITIAL_USERS_JSON", "").strip()
    if json_env:
        try:
            parsed = json.loads(json_env)
            if isinstance(parsed, list):
                users_to_seed.extend(parsed)
        except Exception as e:
            logger.warning(f"[MS3] Error parseando INITIAL_USERS_JSON: {e}")

    # Opción C: Variables de entorno explícitas (INITIAL_ADMIN_* e INITIAL_CURATOR_*)
    admin_email = os.getenv("INITIAL_ADMIN_EMAIL")
    if admin_email:
        users_to_seed.append({
            "email": admin_email.strip().lower(),
            "name": os.getenv("INITIAL_ADMIN_NAME", "Administrador"),
            "last_name": os.getenv("INITIAL_ADMIN_LAST_NAME", "VRIIC"),
            "role": "Admin",
            "orcid": os.getenv("INITIAL_ADMIN_ORCID") or None,
            "dspace_person_id": os.getenv("INITIAL_ADMIN_DSPACE_ID") or None,
        })

    curator_email = os.getenv("INITIAL_CURATOR_EMAIL")
    if curator_email and auth_config.is_dev_or_test:
        users_to_seed.append({
            "email": curator_email.strip().lower(),
            "name": os.getenv("INITIAL_CURATOR_NAME", "Curador"),
            "last_name": os.getenv("INITIAL_CURATOR_LAST_NAME", "VRIIC"),
            "role": "Curador_VRIIC",
            "orcid": os.getenv("INITIAL_CURATOR_ORCID", None),
            "dspace_person_id": os.getenv("INITIAL_CURATOR_DSPACE_ID", None),
        })

    # Usuarios simulados predeterminados ÚNICAMENTE en desarrollo o pruebas
    if not users_to_seed and auth_config.is_mock_allowed:
        users_to_seed = [
            {
                "email": "admin.vriic@usach.cl",
                "name": "Administrador",
                "last_name": "VRIIC",
                "role": "Admin",
                "orcid": None,
                "dspace_person_id": "admin-person-001",
            },
            {
                "email": "curador.vriic@usach.cl",
                "name": "Curador",
                "last_name": "VRIIC",
                "role": "Curador_VRIIC",
                "orcid": "0000-0002-1825-0097",
                "dspace_person_id": "curator-person-002",
            },
            {
                "email": "investigador@usach.cl",
                "name": "Académico",
                "last_name": "Investigador",
                "role": "Academico",
                "orcid": "0000-0001-5000-2000",
                "dspace_person_id": "academic-person-003",
            },
        ]

    allowed_domain = auth_config.OIDC_ALLOWED_DOMAIN
    created = 0
    for u_data in users_to_seed:
        email = u_data.get("email", "").strip().lower()
        if not email:
            continue

        if not email.endswith(f"@{allowed_domain}"):
            logger.warning(f"[MS3 Seed] Omitiendo usuario con correo no institucional (@{allowed_domain}): {email}")
            continue

        existing = db.query(User).filter(User.email == email).first()
        if existing:
            # Preservar siempre el rol y permisos actuales asignados por el Administrador
            continue

        role_name = u_data.get("role", "Academico")
        target_role = roles_map.get(role_name) or roles_map.get("Academico")

        new_user = User(
            id_role=target_role.id,
            name=u_data.get("name", "Usuario"),
            last_name=u_data.get("last_name", "Institucional"),
            email=email,
            sub=u_data.get("sub") or None,
            orcid=u_data.get("orcid"),
            dspace_person_id=u_data.get("dspace_person_id"),
            is_active=True,
            approval_status="APPROVED",
        )
        db.add(new_user)
        created += 1
        logger.info(f"[MS3 Seed] Usuario inicial creado: {email} ({role_name})")

    db.commit()
    return created
