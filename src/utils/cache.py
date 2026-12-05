"""Thread-safe TTL + LRU response cache for deterministic and live task executions."""

from __future__ import annotations

import hashlib
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Generic, TypeVar

T = TypeVar("T")


@dataclass(frozen=True)
class CacheStats:
    """Snapshot of response cache hit/miss metrics."""

    hits: int
    misses: int
    size: int
    max_size: int


@dataclass
class _CacheEntry(Generic[T]):
    value: T
    created_at: float
    expires_at: float


class ResponseCache(Generic[T]):
    """Thread-safe in-memory LRU cache with per-entry TTL expiration."""

    def __init__(self, *, max_size: int = 128, ttl_seconds: float = 300.0) -> None:
        self.max_size = max(1, max_size)
        self.ttl_seconds = max(0.0, ttl_seconds)
        self._lock = threading.RLock()
        self._entries: OrderedDict[str, _CacheEntry[T]] = OrderedDict()
        self._hits = 0
        self._misses = 0

    @staticmethod
    def build_key(
        *,
        task_id: int,
        model_name: str,
        execution_mode: str,
        task_question: str,
        clean_context: str,
        temperature: float = 0.2,
        schema_name: str = "",
    ) -> str:
        """Compute a collision-resistant SHA-256 cache key without storing raw text."""
        digest = hashlib.sha256()
        for part in (
            str(task_id),
            model_name,
            execution_mode,
            f"{float(temperature):.6g}",
            schema_name,
            task_question,
            clean_context,
        ):
            digest.update(part.encode("utf-8"))
            digest.update(b"\x1f")
        return digest.hexdigest()

    def get(self, key: str, *, ttl_seconds: float | None = None) -> T | None:
        """Retrieve a non-expired entry or return None on miss."""
        now = time.monotonic()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                self._misses += 1
                return None
            is_expired = now >= entry.expires_at
            if not is_expired and ttl_seconds is not None and ttl_seconds > 0:
                is_expired = now >= entry.created_at + ttl_seconds
            if is_expired:
                del self._entries[key]
                self._misses += 1
                return None
            self._entries.move_to_end(key)
            self._hits += 1
            return entry.value

    def set(self, key: str, value: T, *, ttl_seconds: float | None = None) -> None:
        """Insert or refresh a cache entry, evicting the oldest if at capacity."""
        now = time.monotonic()
        effective_ttl = self.ttl_seconds if ttl_seconds is None else max(0.0, ttl_seconds)
        expires_at = now + effective_ttl if effective_ttl > 0 else float("inf")
        with self._lock:
            self._entries[key] = _CacheEntry(
                value=value,
                created_at=now,
                expires_at=expires_at,
            )
            self._entries.move_to_end(key)
            while len(self._entries) > self.max_size:
                self._entries.popitem(last=False)

    def clear(self) -> None:
        """Clear all entries and reset hit/miss counters."""
        with self._lock:
            self._entries.clear()
            self._hits = 0
            self._misses = 0

    def stats(self) -> CacheStats:
        """Return current cache hit, miss, and capacity statistics."""
        with self._lock:
            return CacheStats(
                hits=self._hits,
                misses=self._misses,
                size=len(self._entries),
                max_size=self.max_size,
            )


_GLOBAL_RESPONSE_CACHE: ResponseCache = ResponseCache(max_size=128, ttl_seconds=300.0)


def get_response_cache() -> ResponseCache:
    """Return the shared thread-safe response cache instance."""
    return _GLOBAL_RESPONSE_CACHE
