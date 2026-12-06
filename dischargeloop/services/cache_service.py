"""Redis-backed read cache and selective invalidation (strictly cache:* keys)."""

from __future__ import annotations

from typing import Any, Callable

from flask import current_app, has_app_context


def _store():
    if not has_app_context():
        return None
    return current_app.extensions.get("redis_store")


def get_or_set_cache(key: str, ttl_seconds: int, loader: Callable[[], Any]) -> Any:
    """Read JSON payload from Redis cache:* or compute and cache on miss."""
    store = _store()
    if store is not None:
        try:
            cached = store.get_json(key)
            if cached is not None:
                return cached
        except Exception:
            pass
    data = loader()
    if store is not None and data is not None:
        try:
            store.set_json(key, data, ttl_seconds=ttl_seconds)
        except Exception:
            pass
    return data


def delete_cache_keys(*keys: str) -> None:
    """Delete one or more cache:* keys in a single Redis round-trip (best-effort)."""
    store = _store()
    if store is None or not keys:
        return
    try:
        store.delete_many(keys)
    except Exception:
        pass


def invalidate_user_cache(user_id: int | None) -> None:
    if user_id:
        delete_cache_keys(f"cache:user:{user_id}")


def invalidate_patient_cache(
    patient_id: int | None = None,
    *,
    doctor_id: int | None = None,
    nurse_id: int | None = None,
) -> None:
    """Invalidate patient detail, list, and dashboard caches after any mutation."""
    keys = [
        "cache:dash:admin",
        "cache:dash:doctor:all",
        "cache:dash:nurse:all",
        "cache:patients:list:admin",
        "cache:patients:list:all",
        "cache:calls:admin",
        "cache:calls:all",
        "cache:appointments:admin",
        "cache:appointments:all",
        "cache:escalations:admin",
        "cache:escalations:all",
    ]
    if patient_id:
        keys.append(f"cache:patient:detail:{patient_id}")
    if doctor_id:
        keys.extend(
            [
                f"cache:dash:doctor:{doctor_id}",
                f"cache:patients:list:doctor:{doctor_id}",
                f"cache:calls:doctor:{doctor_id}",
                f"cache:appointments:doctor:{doctor_id}",
                f"cache:escalations:doctor:{doctor_id}",
            ]
        )
    if nurse_id:
        keys.extend(
            [
                f"cache:dash:nurse:{nurse_id}",
                f"cache:patients:list:nurse:{nurse_id}",
                f"cache:calls:nurse:{nurse_id}",
                f"cache:appointments:nurse:{nurse_id}",
                f"cache:escalations:nurse:{nurse_id}",
            ]
        )
    # Single SCAN pass over cache:* to avoid 5 separate Redis round-trips while preserving cache:user:* & cache:llm:*
    view_prefixes = ("cache:dash:", "cache:patients:list:", "cache:calls:", "cache:appointments:", "cache:escalations:")
    store = _store()
    if store is not None and store.client is not None:
        try:
            for k in store.client.scan_iter(match="cache:*", count=500):
                if isinstance(k, str) and k.startswith(view_prefixes):
                    keys.append(k)
        except Exception:
            pass
    elif store is not None:
        # In-memory test store cleanup
        for k in list(store._memory_kv.keys()):
            if k.startswith(view_prefixes):
                keys.append(k)

    delete_cache_keys(*set(keys))


def invalidate_slots_cache() -> None:
    """Invalidate cached appointment slot lists."""
    store = _store()
    keys = ["cache:dash:admin", "cache:slots:all"]
    if store is not None and store.client is not None:
        try:
            for k in store.client.scan_iter(match="cache:slots:*", count=50):
                keys.append(k)
        except Exception:
            pass
    elif store is not None:
        for k in list(store._memory_kv.keys()):
            if k.startswith("cache:slots:"):
                keys.append(k)
    delete_cache_keys(*set(keys))
