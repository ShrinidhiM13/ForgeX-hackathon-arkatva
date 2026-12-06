"""Tests for PWA manifest, root-scoped service worker, icons, offline page, and static bundles."""

from __future__ import annotations

import json


def test_pwa_manifest_and_icons_load(test_context):
    client = test_context["client"]

    resp = client.get("/manifest.webmanifest")
    assert resp.status_code == 200
    assert "application/manifest+json" in resp.content_type

    data = json.loads(resp.get_data(as_text=True))
    assert data["short_name"] == "DischargeLoop"
    assert data["start_url"] == "/"
    assert data["scope"] == "/"
    assert data["display"] == "standalone"
    assert data["theme_color"] == "#087E83"
    assert data["background_color"] == "#F8FAF9"

    sizes_seen = set()
    purposes_seen = set()
    for icon in data["icons"]:
        sizes_seen.add(icon["sizes"])
        purposes_seen.add(icon["purpose"])
        r_icon = client.get(icon["src"])
        assert r_icon.status_code == 200, f"Failed icon fetch: {icon['src']}"
        assert r_icon.content_type == "image/png"
        assert len(r_icon.data) > 500

    assert "192x192" in sizes_seen
    assert "512x512" in sizes_seen
    assert {"any", "maskable"}.issubset(purposes_seen)

    r_apple = client.get("/static/pwa/apple-touch-icon.png")
    assert r_apple.status_code == 200


def test_service_worker_headers_and_conservative_caching(test_context):
    client = test_context["client"]

    sw_resp = client.get("/sw.js")
    assert sw_resp.status_code == 200
    assert "javascript" in sw_resp.content_type
    assert "no-store" in sw_resp.headers.get("Cache-Control", "")
    assert sw_resp.headers.get("Service-Worker-Allowed") == "/"

    sw_js = sw_resp.get_data(as_text=True)
    assert "const CACHE_NAME = 'dl-static-" in sw_js
    assert "OFFLINE_URL = '/offline'" in sw_js
    assert "request.method !== 'GET'" in sw_js
    assert "isHtmlNavigation" in sw_js
    assert "fetch(request).catch" in sw_js
    assert "networkResponse.status === 200" in sw_js
    assert "url.pathname.startsWith('/static/')" in sw_js

    # Offline fallback route renders cleanly without auth and contains no patient records
    off_resp = client.get("/offline")
    assert off_resp.status_code == 200
    off_html = off_resp.get_data(as_text=True)
    assert "You're currently offline" in off_html
    assert "Try Again" in off_html
    assert "window.addEventListener('online'" in off_html


def test_landing_and_portal_pwa_wiring_and_compiled_assets(test_context):
    client = test_context["client"]

    # Landing page has manifest link, hidden-by-default install buttons, iOS guide, and compiled CSS
    landing_html = client.get("/").get_data(as_text=True)
    assert 'rel="manifest" href="/manifest.webmanifest"' in landing_html
    assert "data-pwa-install" in landing_html
    assert "data-pwa-ios-guide" in landing_html
    assert "Install App" in landing_html
    assert "landing.min.css" in landing_html
    assert "pwa.js" in landing_html
    assert "cdn.tailwindcss.com" not in landing_html

    # Login page also uses compiled CSS + PWA wiring
    login_html = client.get("/login").get_data(as_text=True)
    assert 'rel="manifest" href="/manifest.webmanifest"' in login_html
    assert "landing.min.css" in login_html
    assert "cdn.tailwindcss.com" not in login_html

    # Authenticated dashboard uses precompiled app.min.css, SVG sprite, app.js, pwa.js
    client.post("/login", data={"email": "admin@test.local", "password": "pass123"})
    dash_html = client.get("/admin/dashboard").get_data(as_text=True)
    assert 'rel="manifest" href="/manifest.webmanifest"' in dash_html
    assert "app.min.css" in dash_html
    assert "sprite.svg?v=" in dash_html
    assert "sprite.svg?v=#" not in dash_html
    assert "app.js" in dash_html
    assert "pwa.js" in dash_html
    assert "cdn.tailwindcss.com" not in dash_html

    # Static assets resolve with 200
    for path in (
        "/static/css/app.min.css",
        "/static/css/landing.min.css",
        "/static/css/theme.css",
        "/static/js/app.js",
        "/static/js/pwa.js",
        "/static/icons/sprite.svg",
    ):
        r = client.get(path)
        assert r.status_code == 200, f"Static asset missing: {path}"
        assert len(r.data) > 200
