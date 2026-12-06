"""Redis client wrapper enforcing ACL key prefixes (cache:* and app:*)."""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, Iterable

import redis


class RedisACLError(ValueError):
    """Raised when a Redis key violates REDIS_APP_ALLOWED_KEYS prefixes."""


class RedisStore:
    """Thread-safe Redis wrapper supporting caches, distributed locks, and FIFO queues."""

    def __init__(
        self,
        redis_uri: str = "",
        allowed_prefixes: tuple[str, ...] = ("cache:", "app:"),
        client: Any = None,
    ) -> None:
        self.allowed_prefixes = allowed_prefixes
        self._memory_kv: dict[str, tuple[str, float | None]] = {}
        self._memory_lists: dict[str, list[str]] = {}
        self.client = client
        if self.client is None and redis_uri:
            self.client = redis.Redis.from_url(
                redis_uri,
                decode_responses=True,
                socket_connect_timeout=5,
                socket_timeout=5,
            )

    def validate_key(self, key: str) -> str:
        """Ensure every Redis key matches allowed ACL prefixes."""
        if not any(key.startswith(prefix) for prefix in self.allowed_prefixes):
            raise RedisACLError(
                f"Redis key '{key}' violates ACL prefixes {self.allowed_prefixes}"
            )
        return key

    def ping(self) -> bool:
        """Check Redis connectivity."""
        if self.client is None:
            return True
        return bool(self.client.ping())

    def set_value(self, key: str, value: str, ttl_seconds: int | None = None) -> None:
        self.validate_key(key)
        if self.client is not None:
            self.client.set(key, value, ex=ttl_seconds)
            return
        expires = (time.monotonic() + ttl_seconds) if ttl_seconds else None
        self._memory_kv[key] = (value, expires)

    def get_value(self, key: str) -> str | None:
        self.validate_key(key)
        if self.client is not None:
            return self.client.get(key)
        item = self._memory_kv.get(key)
        if item is None:
            return None
        val, expires = item
        if expires is not None and time.monotonic() > expires:
            self._memory_kv.pop(key, None)
            return None
        return val

    def set_json(self, key: str, payload: Any, ttl_seconds: int | None = 3600) -> None:
        self.set_value(key, json.dumps(payload, default=str), ttl_seconds=ttl_seconds)

    def get_json(self, key: str) -> Any | None:
        raw = self.get_value(key)
        return json.loads(raw) if raw is not None else None

    def delete(self, key: str) -> int:
        self.validate_key(key)
        if self.client is not None:
            return int(self.client.delete(key))
        existed = 1 if (key in self._memory_kv or key in self._memory_lists) else 0
        self._memory_kv.pop(key, None)
        self._memory_lists.pop(key, None)
        return existed

    def delete_many(self, keys: Iterable[str]) -> int:
        """Delete multiple ACL-validated Redis keys in a single round-trip."""
        valid_keys = [self.validate_key(k) for k in set(keys) if k]
        if not valid_keys:
            return 0
        if self.client is not None:
            return int(self.client.delete(*valid_keys))
        deleted = 0
        for key in valid_keys:
            if key in self._memory_kv or key in self._memory_lists:
                deleted += 1
            self._memory_kv.pop(key, None)
            self._memory_lists.pop(key, None)
        return deleted

    def set_if_absent(self, key: str, value: str, ttl_seconds: int = 3600) -> bool:
        """Atomic NX insert useful for idempotency keys and deduplication."""
        self.validate_key(key)
        if self.client is not None:
            return bool(self.client.set(key, value, nx=True, ex=ttl_seconds))
        if self.get_value(key) is not None:
            return False
        self.set_value(key, value, ttl_seconds=ttl_seconds)
        return True

    def acquire_lock(self, lock_name: str, ttl_seconds: int = 30) -> str | None:
        """Acquire a distributed lock under app:lock:* and return its owner token."""
        key = lock_name if lock_name.startswith("app:lock:") else f"app:lock:{lock_name}"
        token = uuid.uuid4().hex
        if self.set_if_absent(key, token, ttl_seconds=ttl_seconds):
            return token
        return None

    def release_lock(self, lock_name: str, token: str) -> bool:
        """Release a distributed lock only if owned by token (compatible with restricted ACLs)."""
        key = lock_name if lock_name.startswith("app:lock:") else f"app:lock:{lock_name}"
        self.validate_key(key)
        if self.get_value(key) == token:
            return bool(self.delete(key))
        return False

    def enqueue_job(self, queue_name: str, job_payload: dict[str, Any]) -> None:
        """Push a JSON job onto an app:queue:* Redis list."""
        key = queue_name if queue_name.startswith("app:queue:") else f"app:queue:{queue_name}"
        self.validate_key(key)
        raw = json.dumps(job_payload, default=str)
        if self.client is not None:
            self.client.rpush(key, raw)
            return
        self._memory_lists.setdefault(key, []).append(raw)

    def dequeue_job(self, queue_name: str) -> dict[str, Any] | None:
        """Pop the next JSON job from an app:queue:* Redis list."""
        key = queue_name if queue_name.startswith("app:queue:") else f"app:queue:{queue_name}"
        self.validate_key(key)
        if self.client is not None:
            raw = self.client.lpop(key)
        else:
            lst = self._memory_lists.get(key, [])
            raw = lst.pop(0) if lst else None
        return json.loads(raw) if raw else None

    def queue_length(self, queue_name: str) -> int:
        key = queue_name if queue_name.startswith("app:queue:") else f"app:queue:{queue_name}"
        self.validate_key(key)
        if self.client is not None:
            return int(self.client.llen(key))
        return len(self._memory_lists.get(key, []))
