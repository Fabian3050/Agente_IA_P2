import asyncio
import time
from typing import Any, Dict, Optional
import httpx

DEFAULT_PROVIDER_MIN_INTERVALS: Dict[str, float] = {
    "crossref": 0.05,          # ~20 req/s (Polite Pool)
    "openalex": 0.10,          # 10 req/s
    "semanticscholar": 1.00,   # 1 req/s sin API key elevada
    "europepmc": 0.15,         # ~6-7 req/s
    "unpaywall": 0.10,         # 10 req/s
}


class ProviderRateLimiter:
    """Limitador asíncrono por proveedor con respeto de Retry-After ante HTTP 429."""

    def __init__(self, min_intervals: Optional[Dict[str, float]] = None):
        self.min_intervals = dict(min_intervals or DEFAULT_PROVIDER_MIN_INTERVALS)
        self._last_call: Dict[str, float] = {}
        self._locks: Dict[str, asyncio.Lock] = {}

    def _get_lock(self, provider: str) -> asyncio.Lock:
        if provider not in self._locks:
            self._locks[provider] = asyncio.Lock()
        return self._locks[provider]

    async def acquire(self, provider: str) -> None:
        key = provider.lower()
        interval = self.min_intervals.get(key, 0.1)
        lock = self._get_lock(key)
        async with lock:
            now = time.monotonic()
            last = self._last_call.get(key, 0.0)
            wait = interval - (now - last)
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_call[key] = time.monotonic()

    async def get(
        self,
        client: httpx.AsyncClient,
        url: str,
        provider: str,
        max_retries: int = 2,
        **kwargs: Any,
    ) -> httpx.Response:
        for attempt in range(max_retries + 1):
            await self.acquire(provider)
            resp = await client.get(url, **kwargs)
            if resp.status_code != 429 and resp.status_code < 500:
                return resp
            if attempt >= max_retries:
                raise httpx.HTTPStatusError("Proveedor temporalmente no disponible", request=resp.request, response=resp)

            retry_after_raw = resp.headers.get("Retry-After") if getattr(resp, "headers", None) else None
            delay = 2.0 * (2 ** attempt)
            if retry_after_raw:
                try:
                    delay = max(0.5, min(float(retry_after_raw), 15.0))
                except (ValueError, TypeError):
                    pass
            await asyncio.sleep(delay)
        return resp


rate_limiter = ProviderRateLimiter()
