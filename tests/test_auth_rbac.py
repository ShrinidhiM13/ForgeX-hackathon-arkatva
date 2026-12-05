"""Tests for authentication and role-based access control."""

from __future__ import annotations


def _login(client, email: str, password: str = "pass123"):
    return client.post("/login", data={"email": email, "password": password}, follow_redirects=False)


def test_role_login_redirects_and_rbac(test_context):
    client = test_context["client"]

    # Unauthenticated API rejected with 401
    assert client.get("/api/patients").status_code == 401

    # Nurse login -> nurse dashboard, blocked from admin & doctor discharge
    resp = _login(client, "nurse@test.local")
    assert resp.status_code == 302
    assert "/nurse/dashboard" in resp.headers["Location"]
    assert client.get("/admin/dashboard").status_code == 403
    assert client.get("/doctor/discharge/new").status_code == 403
    assert client.get("/nurse/dashboard").status_code == 200

    # Doctor login -> doctor dashboard, blocked from admin
    resp = _login(client, "doc@test.local")
    assert resp.status_code == 302
    assert "/doctor/dashboard" in resp.headers["Location"]
    assert client.get("/admin/dashboard").status_code == 403
    assert client.get("/doctor/dashboard").status_code == 200

    # Admin login -> full access
    resp = _login(client, "admin@test.local")
    assert resp.status_code == 302
    assert "/admin/dashboard" in resp.headers["Location"]
    assert client.get("/admin/dashboard").status_code == 200
    assert client.get("/api/health").status_code == 200
