"""Thin client for the env0 public REST API.

Auth is HTTP Basic where the username is the API key id and the password is the
API key secret. env0 issues these together as a single ``keyId:keySecret``
string, so that is what this client accepts.

Base URL defaults to the env0 SaaS API (``https://api.env0.com``); override it
for self-hosted installs.
"""

from __future__ import annotations

import logging
import time
from typing import Any

import requests

from . import __version__

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api.env0.com"
RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})


class Env0ApiError(RuntimeError):
    """Raised when the API returns a non-retryable, non-2xx response."""

    def __init__(self, method: str, url: str, status: int, body: str) -> None:
        super().__init__(f"{method} {url} -> HTTP {status}: {body[:500]}")
        self.status = status
        self.url = url


class Env0Client:
    def __init__(
        self,
        api_key: str,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = 60.0,
        max_retries: int = 4,
    ) -> None:
        if ":" not in api_key:
            raise ValueError(
                "api_key must be in 'keyId:keySecret' format "
                "(the value shown once when you create an env0 API key)"
            )
        key_id, key_secret = api_key.split(":", 1)
        session = requests.Session()
        session.auth = (key_id, key_secret)
        session.headers.update(
            {
                "Accept": "application/json",
                "User-Agent": f"env0-org-migrator/{__version__}",
            }
        )
        self._session = session
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.max_retries = max_retries

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        """GET a path and return decoded JSON.

        ``None``-valued params are dropped so callers can pass optional query
        params unconditionally. Retries transient errors with backoff and honors
        ``Retry-After`` on 429s.
        """
        url = f"{self.base_url}/{path.lstrip('/')}"
        clean = {k: v for k, v in (params or {}).items() if v is not None}
        attempt = 0
        while True:
            logger.debug("GET %s params=%s (attempt %d)", url, clean, attempt + 1)
            resp = self._session.get(url, params=clean, timeout=self.timeout)
            if resp.status_code in RETRYABLE_STATUSES and attempt < self.max_retries:
                wait = self._retry_after(resp, attempt)
                logger.warning(
                    "GET %s -> %d, retrying in %.1fs", resp.url, resp.status_code, wait
                )
                time.sleep(wait)
                attempt += 1
                continue
            if not resp.ok:
                raise Env0ApiError("GET", resp.url, resp.status_code, resp.text)
            if not resp.content:
                return None
            return resp.json()

    @staticmethod
    def _retry_after(resp: requests.Response, attempt: int) -> float:
        header = resp.headers.get("Retry-After")
        if header:
            try:
                return float(header)
            except ValueError:
                pass
        return float(min(2 ** attempt, 30))
