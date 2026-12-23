"""Identidades de autoría institucional, independientes de propuestas enriquecidas."""
import re
import uuid
from typing import Any

_ORCID = re.compile(r"(?:https?://orcid\.org/)?([0-9]{4}-[0-9]{4}-[0-9]{4}-[0-9]{3}[0-9Xx])", re.I)
_AUTHOR_ORCID_FIELDS = ("dc.contributor.author.orcid", "dc.contributor.author.identifier.orcid")


def normalize_orcid(value: Any):
    """Formato exacto y dígito de control ISO 7064 MOD 11-2."""
    if not isinstance(value, str):
        return None
    match = _ORCID.fullmatch(value.strip())
    if not match:
        return None
    identifier = match.group(1).upper()
    digits = identifier.replace("-", "")
    total = 0
    for digit in digits[:-1]:
        total = (total + int(digit)) * 2
    check = (12 - total % 11) % 11
    return identifier if digits[-1] == ("X" if check == 10 else str(check)) else None


def normalize_person_id(value):
    if not isinstance(value, str):
        return None
    try:
        identifier = uuid.UUID(value.strip())
        return str(identifier) if identifier.int else None
    except ValueError:
        return None


def extract_author_identities(metadata):
    """Solo campos institucionales explícitos de autoría; nunca texto libre.

    La autoridad de dc.contributor.author puede ser un UUID de Person o un
    ORCID. Si el repositorio declara confianza, se exige autoridad aceptada.
    """
    identities = set()
    if not isinstance(metadata, dict):
        return identities
    authors = metadata.get("dc.contributor.author")
    if isinstance(authors, list):
        for author in authors:
            if not isinstance(author, dict):
                continue
            confidence = author.get("confidence")
            if confidence is not None and (
                type(confidence) is not int or confidence < 600
            ):
                continue
            authority = author.get("authority")
            person_id = normalize_person_id(authority)
            orcid = normalize_orcid(authority)
            if isinstance(authority, str):
                for prefix in ("will be referenced::ORCID::", "will be generated::ORCID::"):
                    if authority.startswith(prefix):
                        orcid = normalize_orcid(authority[len(prefix):])
            if person_id:
                identities.add(("person", person_id))
            if orcid:
                identities.add(("orcid", orcid))

    for field in _AUTHOR_ORCID_FIELDS:
        entries = metadata.get(field)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            orcid = normalize_orcid(entry.get("value"))
            if orcid:
                identities.add(("orcid", orcid))
    return identities


def extract_person_orcid(metadata):
    """ORCID único del perfil Person institucional, no campos de publicación."""
    if not isinstance(metadata, dict):
        return None
    entries = metadata.get("person.identifier.orcid")
    if not isinstance(entries, list) or not entries:
        return None
    values = [normalize_orcid(entry.get("value")) if isinstance(entry, dict) else None
              for entry in entries]
    return values[0] if None not in values and len(set(values)) == 1 else None


def academic_identities(claims):
    """Para autorizar se exige el ORCID del JWT, no un UUID Person suministrado."""
    orcid = normalize_orcid(claims.get("orcid"))
    return {("orcid", orcid)} if orcid else set()


def matches_academic_authorship(claims, metadata):
    return bool(academic_identities(claims) & extract_author_identities(metadata))


def build_person_orcid_map(profiles):
    """No resolver por ORCID si aparece asociado a perfiles Person distintos."""
    by_orcid = {}
    for person, orcid in profiles.items():
        if orcid:
            by_orcid.setdefault(orcid, set()).add(person)
    return {next(iter(persons)): orcid for orcid, persons in by_orcid.items() if len(persons) == 1}
