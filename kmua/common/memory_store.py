import time
from collections import OrderedDict
from collections.abc import Iterable
from typing import Any

from kmua.config import app_config

_DEFAULT_LOCAL_MAXSIZE = 50_000


class _MemStore:
    def __init__(self) -> None:
        self._data: dict[str, Any] = {}

    async def set(self, key: str, value: Any) -> None:
        self._data[key] = value

    async def get(self, key: str, default: Any = None) -> Any:
        return self._data.get(key, default)

    async def delete(self, key: str) -> bool:
        try:
            del self._data[key]
            return True
        except KeyError:
            return False


memstore = _MemStore()


class _BoundedTTLCache:
    """In-process LRU + lazy-expiry TTL cache with zero event-loop timers.

    Replaces aiocache's SimpleMemoryCache, which has no size cap and schedules
    one ``loop.call_later`` TimerHandle per key (accumulating hundreds of
    thousands of live timers and unbounded memory under busy group traffic).
    """

    def __init__(self, maxsize: int = _DEFAULT_LOCAL_MAXSIZE) -> None:
        self._maxsize = maxsize
        self._cache: OrderedDict[str, tuple[float | None, Any]] = OrderedDict()

    def _evict_if_needed(self, now: float) -> None:
        if len(self._cache) < self._maxsize:
            return
        # Drop expired entries from the oldest end first (bounded scan).
        scanned = 0
        for key in list(self._cache.keys()):
            if scanned >= 256 and len(self._cache) < self._maxsize:
                break
            scanned += 1
            expires_at, _ = self._cache[key]
            if expires_at is not None and expires_at <= now:
                del self._cache[key]
            elif scanned >= 256:
                break
        while len(self._cache) >= self._maxsize:
            self._cache.popitem(last=False)

    async def set(self, key: str, value: Any, ttl: int | float | None = None) -> None:
        now = time.monotonic()
        expires_at = (now + ttl) if ttl and ttl > 0 else None
        if key in self._cache:
            self._cache.move_to_end(key)
        else:
            self._evict_if_needed(now)
        self._cache[key] = (expires_at, value)

    async def get(self, key: str, default: Any = None) -> Any:
        entry = self._cache.get(key)
        if entry is None:
            return default
        expires_at, value = entry
        if expires_at is not None and expires_at <= time.monotonic():
            del self._cache[key]
            return default
        self._cache.move_to_end(key)
        return value

    async def delete(self, key: str) -> bool:
        return self._cache.pop(key, None) is not None

    async def delete_prefix(self, prefix: str) -> int:
        keys = [key for key in self._cache if key.startswith(prefix)]
        for key in keys:
            del self._cache[key]
        return len(keys)

    async def clear(self) -> None:
        self._cache.clear()


class _MemTTLCache:
    def __init__(self) -> None:
        self._is_redis = bool(app_config.redis)
        if self._is_redis:
            from aiocache import RedisCache
            from aiocache.serializers import PickleSerializer

            self.cache: Any = RedisCache(
                serializer=PickleSerializer(),
                namespace="kmua",
                endpoint=app_config.redis_endpoint,
                port=app_config.redis_port,
                db=app_config.redis_db,
                password=app_config.redis_password,
            )
        else:
            self.cache = _BoundedTTLCache()

    async def set(self, key: str, value: Any, ttl: int = 0) -> None:
        if ttl <= 0:
            await self.cache.set(key, value)
            return
        await self.cache.set(key, value, ttl=ttl)

    async def get(self, key: str, default: Any = None) -> Any:
        return await self.cache.get(key, default)

    async def get_many(self, keys: Iterable[str]) -> list[Any]:
        key_list = list(keys)
        if not key_list:
            return []
        if self._is_redis:
            return await self.cache.multi_get(key_list)
        return [await self.cache.get(k, None) for k in key_list]

    async def delete(self, key: str) -> bool:
        return await self.cache.delete(key)

    async def delete_prefix(self, prefix: str) -> int:
        if not self._is_redis:
            return await self.cache.delete_prefix(prefix)
        namespace = getattr(self.cache, "namespace", None)
        pattern = f"{namespace}:{prefix}" if namespace else prefix
        keys = [key async for key in self.cache.client.scan_iter(match=f"{pattern}*")]
        if keys:
            await self.cache.client.delete(*keys)
        return len(keys)


memttlcache = _MemTTLCache()

__all__ = ["memstore", "memttlcache"]
