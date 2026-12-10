"""Shared plumbing for the simpler sources: bounded, retried GETs and a six-hour result cache."""

import json
import time
from pathlib import Path

import httpx

from . import USER_AGENT
from .ticketmaster import ProviderError


class Reader:
    name = "Source"

    def __init__(self, cache_path=None, client=None, sleep=time.sleep, request_budget=200, delay=0.5,
                 user_agent=USER_AGENT, timeout=60):
        self.client = client or httpx.Client(timeout=timeout, follow_redirects=True,
                                             headers={"User-Agent": user_agent})
        self.owns_client = client is None
        self.cache_path = Path(cache_path) if cache_path else None
        self.sleep = sleep
        self.request_budget = request_budget
        self.delay = delay
        self.requests = 0
        self.cache_used = False

    def close(self):
        if self.owns_client:
            self.client.close()

    def get(self, url, params=None):
        for attempt in range(3):
            if self.requests >= self.request_budget:
                raise ProviderError(f"{self.name} request budget exhausted; source incomplete")
            self.sleep(self.delay)
            self.requests += 1
            try:
                response = self.client.get(url, params=params)
            except httpx.HTTPError:
                if attempt < 2:
                    self.sleep(5 * 2 ** attempt)
                    continue
                raise ProviderError(f"{self.name} network failure; source unavailable") from None
            if (response.status_code == 429 or response.status_code >= 500) and attempt < 2:
                self.sleep(5 * 2 ** attempt)
                continue
            if response.status_code != 200:
                raise ProviderError(f"{self.name} HTTP {response.status_code}; source unavailable")
            return response

    def get_json(self, url, params=None):
        try:
            data = self.get(url, params).json()
        except ValueError:
            raise ProviderError(f"{self.name} returned invalid data; source incomplete") from None
        if not isinstance(data, dict):
            raise ProviderError(f"{self.name} returned invalid data; source incomplete")
        return data

    def cached(self, key, max_age=6 * 3600):
        if not self.cache_path or not self.cache_path.exists():
            return None
        try:
            cache = json.loads(self.cache_path.read_text())
            if cache["key"] == key and 0 <= time.time() - cache["saved_at"] < max_age and isinstance(cache["events"], list):
                self.cache_used = True
                return cache["events"]
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return None

    def save(self, key, events):
        if not self.cache_path:
            return
        self.cache_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = self.cache_path.with_suffix(".tmp")
        temporary.write_text(json.dumps({"saved_at": time.time(), "key": key, "events": events}, ensure_ascii=False))
        temporary.chmod(0o600)
        temporary.replace(self.cache_path)
