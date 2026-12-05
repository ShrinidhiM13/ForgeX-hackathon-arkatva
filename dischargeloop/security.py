"""Authentication, session user resolution, and role-based access control."""

from __future__ import annotations

from dataclasses import dataclass
from functools import wraps
from typing import Callable

from flask import abort, current_app, g, jsonify, redirect, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from dischargeloop.models import Patient, User


@dataclass(frozen=True)
class CachedUser:
    """Lightweight Redis-cached user identity avoiding MySQL lookup on every request."""

    id: int
    email: str
    full_name: str
    role: str
    phone: str | None
    department: str | None
    is_active: bool

ROLE_DASHBOARD_ENDPOINTS = {
    "admin": "admin.dashboard",
    "doctor": "doctor.dashboard",
    "nurse": "nurse.dashboard",
}


def hash_password(raw_password: str) -> str:
    """Hash a password using Werkzeug's PBKDF2-SHA256 helper."""
    return generate_password_hash(raw_password)


def verify_password(password_hash: str, raw_password: str) -> bool:
    """Verify a raw password against its stored hash."""
    return check_password_hash(password_hash, raw_password)


def cache_user_record(user: User | CachedUser) -> None:
    """Store user identity snapshot in Redis cache:user:{id}."""
    store = current_app.extensions.get("redis_store")
    if store is None:
        return
    try:
        store.set_json(
            f"cache:user:{user.id}",
            {
                "id": user.id,
                "email": user.email,
                "full_name": user.full_name,
                "role": user.role,
                "phone": user.phone,
                "department": user.department,
                "is_active": bool(user.is_active),
            },
            ttl_seconds=300,
        )
    except Exception:
        pass


def load_current_user() -> User | CachedUser | None:
    """Resolve the active logged-in user via Redis cache first, falling back to MySQL."""
    user_id = session.get("user_id")
    if not user_id:
        g.current_user = None
        return None

    uid = int(user_id)
    store = current_app.extensions.get("redis_store")
    if store is not None:
        try:
            cached = store.get_json(f"cache:user:{uid}")
            if isinstance(cached, dict) and cached.get("is_active"):
                cu = CachedUser(
                    id=int(cached["id"]),
                    email=cached["email"],
                    full_name=cached["full_name"],
                    role=cached["role"],
                    phone=cached.get("phone"),
                    department=cached.get("department"),
                    is_active=True,
                )
                g.current_user = cu
                return cu
        except Exception:
            pass

    db = current_app.extensions["db"].get_session()
    user = db.get(User, uid)
    if not user or not user.is_active:
        session.clear()
        g.current_user = None
        return None
    cache_user_record(user)
    g.current_user = user
    return user


def _is_api_request() -> bool:
    return request.path.startswith("/api/") or request.accept_mimetypes.best == "application/json"


def login_required(fn: Callable) -> Callable:
    """Require an authenticated active user."""

    @wraps(fn)
    def wrapper(*args, **kwargs):
        user = getattr(g, "current_user", None) or load_current_user()
        if user is None:
            if _is_api_request():
                return jsonify({"error": "Authentication required"}), 401
            return redirect(url_for("auth.login", next=request.path))
        return fn(*args, **kwargs)

    return wrapper


def roles_required(*allowed_roles: str) -> Callable:
    """Enforce server-side role authorization."""

    def decorator(fn: Callable) -> Callable:
        @wraps(fn)
        @login_required
        def wrapper(*args, **kwargs):
            user: User = g.current_user
            if user.role not in allowed_roles:
                if _is_api_request():
                    return jsonify({"error": "Forbidden", "required_roles": list(allowed_roles)}), 403
                abort(403)
            return fn(*args, **kwargs)

        return wrapper

    return decorator


def can_access_patient(user: User | CachedUser, patient: Patient | dict) -> bool:
    """Check whether a staff user has access to a given patient record."""
    if user.role == "admin":
        return True
    if isinstance(patient, dict):
        doc_id = patient.get("assigned_doctor_id")
        nurse_id = patient.get("assigned_nurse_id")
    else:
        doc_id = patient.assigned_doctor_id
        nurse_id = patient.assigned_nurse_id
    if user.role == "doctor":
        return doc_id in (None, user.id)
    if user.role == "nurse":
        return nurse_id in (None, user.id)
    return False
