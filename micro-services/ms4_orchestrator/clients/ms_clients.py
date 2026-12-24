import os
import httpx
import uuid
from common.service_auth import service_headers
from typing import Dict, Any, Optional, List

MS1_URL = os.getenv("MS1_RETRIEVAL_URL", "http://localhost:8001")
MS2_URL = os.getenv("MS2_CLASSIFICATION_URL", "http://localhost:8002")
MS3_URL = os.getenv("MS3_AUTH_URL", "http://localhost:8003")


class MS1Client:
    async def retrieve(
        self,
        item_id: uuid.UUID,
        doi: Optional[str],
        title: Optional[str],
        excluded_dois: Optional[List[str]] = None,
        excluded_titles: Optional[List[str]] = None,
        excluded_sources: Optional[List[str]] = None,
        alternative_titles: Optional[List[str]] = None,
        author: Optional[str] = None,
        year: Optional[int] = None,
    ) -> Dict[str, Any]:
        url = f"{MS1_URL.rstrip('/')}/retrieve"
        payload: Dict[str, Any] = {
            "item_id": str(item_id),
            "doi": doi,
            "title": title
        }
        if excluded_dois:
            payload["excluded_dois"] = excluded_dois
        if excluded_titles:
            payload["excluded_titles"] = excluded_titles
        if excluded_sources:
            payload["excluded_sources"] = excluded_sources
        if alternative_titles:
            payload["alternative_titles"] = alternative_titles
        if author:
            payload["author"] = author
        if year is not None:
            payload["year"] = year
        async with httpx.AsyncClient(follow_redirects=False, trust_env=False, timeout=45.0) as client:
            resp = await client.post(url, json=payload, headers=service_headers("ms1"))
            resp.raise_for_status()
            return resp.json()


class MS2Client:
    async def get_categories(self, scheme: str) -> List[Dict[str, str]]:
        async with httpx.AsyncClient(follow_redirects=False, trust_env=False, timeout=10.0) as client:
            resp = await client.get(f"{MS2_URL.rstrip('/')}/categories", params={"scheme": scheme},
                                    headers=service_headers("ms2"))
            resp.raise_for_status()
            rows = resp.json()
            if not isinstance(rows, list) or not rows or any(
                not isinstance(r, dict) or r.get("scheme") != scheme or
                not isinstance(r.get("code"), str) or not isinstance(r.get("name"), str)
                for r in rows
            ):
                raise ValueError("Catálogo de clasificación no disponible")
            return rows

    async def classify(
        self,
        item_id: uuid.UUID,
        title: Optional[str],
        abstract: Optional[str],
        keywords: Optional[str],
        persist: bool = True,
    ) -> Dict[str, Any]:
        url = f"{MS2_URL.rstrip('/')}/classify"
        payload = {
            "item_id": str(item_id),
            "title": title,
            "abstract": abstract,
            "keywords": keywords,
            "temperature": 0.0,
            "repetition_number": 1,
            "persist": persist,
        }
        async with httpx.AsyncClient(follow_redirects=False, trust_env=False, timeout=90.0) as client:
            resp = await client.post(url, json=payload, headers=service_headers("ms2"))
            resp.raise_for_status()
            return resp.json()


class MS3Client:
    async def record_audit(
        self,
        user_id: Optional[Any] = None,
        item_id: Optional[Any] = None,
        action: str = "Acción",
        previous_value: Optional[Dict[str, Any]] = None,
        new_value: Optional[Dict[str, Any]] = None,
        rejection_reason: Optional[str] = None,
        proposal_id: Optional[Any] = None,
        field_proposal_id: Optional[Any] = None,
        event_id: Optional[Any] = None,
    ) -> Dict[str, Any]:
        url = f"{MS3_URL.rstrip('/')}/audit/"
        resolved_prop = proposal_id if proposal_id is not None else item_id
        payload = {
            "user_id": str(user_id) if user_id else None,
            "proposal_id": str(resolved_prop) if resolved_prop else None,
            "field_proposal_id": str(field_proposal_id) if field_proposal_id else None,
            "event_id": str(event_id) if event_id else None,
            "item_id": str(item_id) if item_id else None,
            "action": action,
            "previous_value": previous_value,
            "new_value": new_value,
            "rejection_reason": rejection_reason
        }
        async with httpx.AsyncClient(follow_redirects=False, trust_env=False, timeout=10.0) as client:
            resp = await client.post(url, json=payload, headers=service_headers("ms3"))
            resp.raise_for_status()
            return resp.json()

    def record_audit_sync(
        self,
        user_id: Optional[Any] = None,
        item_id: Optional[Any] = None,
        action: str = "Acción",
        previous_value: Optional[Dict[str, Any]] = None,
        new_value: Optional[Dict[str, Any]] = None,
        rejection_reason: Optional[str] = None,
        proposal_id: Optional[Any] = None,
        field_proposal_id: Optional[Any] = None,
        event_id: Optional[Any] = None,
    ) -> Optional[Dict[str, Any]]:
        url = f"{MS3_URL.rstrip('/')}/audit/"
        resolved_prop = proposal_id if proposal_id is not None else item_id
        payload = {
            "user_id": str(user_id) if user_id else None,
            "proposal_id": str(resolved_prop) if resolved_prop else None,
            "field_proposal_id": str(field_proposal_id) if field_proposal_id else None,
            "event_id": str(event_id) if event_id else None,
            "item_id": str(item_id) if item_id else None,
            "action": action,
            "previous_value": previous_value,
            "new_value": new_value,
            "rejection_reason": rejection_reason
        }
        try:
            with httpx.Client(follow_redirects=False, trust_env=False, timeout=5.0) as client:
                resp = client.post(url, json=payload, headers=service_headers("ms3"))
                if resp.status_code in (200, 201):
                    return resp.json()
                return None
        except Exception:
            return None

    async def get_recent_activity(self, limit: int = 10) -> list:
        url = f"{MS3_URL.rstrip('/')}/audit/?limit={limit}"
        async with httpx.AsyncClient(follow_redirects=False, trust_env=False, timeout=10.0) as client:
            resp = await client.get(url)
            if resp.status_code == 200:
                return resp.json()
            return []

    def get_recent_activity_sync(self, limit: int = 10) -> list:
        url = f"{MS3_URL.rstrip('/')}/audit/?limit={limit}"
        try:
            with httpx.Client(follow_redirects=False, trust_env=False, timeout=2.5) as client:
                resp = client.get(url)
                if resp.status_code == 200:
                    return resp.json()
                return []
        except Exception:
            return []

    async def verify_role(self, user_id: uuid.UUID, required_role: str) -> bool:
        url = f"{MS3_URL.rstrip('/')}/auth/verify-role"
        params = {"user_id": str(user_id), "required_role": required_role}
        async with httpx.AsyncClient(follow_redirects=False, trust_env=False, timeout=10.0) as client:
            resp = await client.get(url, params=params, headers=service_headers("ms3"))
            return resp.status_code == 200

    async def introspect_token(self, token: str) -> Dict[str, Any]:
        url = f"{MS3_URL.rstrip('/')}/auth/introspect"
        async with httpx.AsyncClient(follow_redirects=False, trust_env=False, timeout=10.0) as client:
            resp = await client.post(url, json={"token": token}, headers=service_headers("ms3"))
            if resp.status_code == 200:
                return resp.json()
            return {"active": False}

