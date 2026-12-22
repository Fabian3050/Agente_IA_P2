"""SEG-06: persisted session identifiers; never persist bearer tokens."""
from datetime import datetime
from uuid import UUID
from fastapi import HTTPException
from common.rbac import normalize_role
from common.session_jwt import verify_session_token
from models import User, AuthSession


def utcnow():
    return datetime.utcnow()


def reject():
    raise HTTPException(401, "Sesión inválida, revocada o expirada", headers={"WWW-Authenticate": "Bearer"})


def identity_snapshot(user):
    return (user.id_role, user.is_active, user.approval_status, user.orcid, user.dspace_person_id, user.sub)


def revoke_user_sessions(db, user_id):
    db.query(AuthSession).filter(
        AuthSession.user_id == user_id, AuthSession.revoked_at.is_(None)
    ).update({AuthSession.revoked_at: utcnow()}, synchronize_session=False)


def register_session(db, user, token):
    claims = verify_session_token(token)
    db.add(AuthSession(
        jti=UUID(claims["jti"]), user_id=user.id,
        expires_at=datetime.utcfromtimestamp(claims["exp"]),
    ))
    db.flush()


def resolve_session(db, claims):
    user = db.query(User).filter(User.id == UUID(claims["sub"])).first()
    record = db.query(AuthSession).filter(
        AuthSession.jti == UUID(claims["jti"]), AuthSession.user_id == UUID(claims["sub"])
    ).first()
    if not record or record.revoked_at is not None or record.expires_at <= utcnow() or not user:
        reject()
    if not user.is_active or user.approval_status != "APPROVED":
        reject()
    if not user.role or normalize_role(user.role.name) != normalize_role(claims.get("role")):
        reject()
    if (user.orcid, user.dspace_person_id) != (claims.get("orcid"), claims.get("dspace_person_id")):
        reject()
    return user
