"""Progressive Web App routes: manifest, root-scoped service worker, and offline fallback."""

from __future__ import annotations

import hashlib
import json
from functools import lru_cache
from pathlib import Path

from flask import Blueprint, Response, make_response, render_template, url_for

pwa_bp = Blueprint("pwa", __name__)

_STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


@lru_cache(maxsize=1)
def get_asset_version() -> str:
    """Compute a deterministic cache-busting hash across static JS, CSS, SVG, and PWA assets."""
    digest = hashlib.sha256()
    watched_files = (
        _STATIC_DIR / "css" / "theme.css",
        _STATIC_DIR / "css" / "app.min.css",
        _STATIC_DIR / "css" / "landing.min.css",
        _STATIC_DIR / "js" / "app.js",
        _STATIC_DIR / "js" / "pwa.js",
        _STATIC_DIR / "icons" / "sprite.svg",
        _STATIC_DIR / "pwa" / "icon-192.png",
        _STATIC_DIR / "pwa" / "icon-512.png",
    )
    for path in watched_files:
        if path.is_file():
            digest.update(path.name.encode("utf-8"))
            digest.update(path.read_bytes())
    return digest.hexdigest()[:10] or "1"


@pwa_bp.route("/manifest.webmanifest", methods=["GET"])
def manifest():
    """Serve Web App Manifest with DischargeLoop branding and relative scope."""
    payload = {
        "id": "/",
        "name": "DischargeLoop — Post-Discharge Care",
        "short_name": "DischargeLoop",
        "description": (
            "Automated hospital discharge care plans, English/Indian-English patient voice check-ins, "
            "appointment coordination, and nurse escalations."
        ),
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "orientation": "any",
        "background_color": "#F8FAF9",
        "theme_color": "#087E83",
        "categories": ["medical", "healthcare", "productivity"],
        "icons": [
            {
                "src": url_for("static", filename="pwa/icon-192.png"),
                "sizes": "192x192",
                "type": "image/png",
                "purpose": "any",
            },
            {
                "src": url_for("static", filename="pwa/icon-512.png"),
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "any",
            },
            {
                "src": url_for("static", filename="pwa/icon-maskable-192.png"),
                "sizes": "192x192",
                "type": "image/png",
                "purpose": "maskable",
            },
            {
                "src": url_for("static", filename="pwa/icon-maskable-512.png"),
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "maskable",
            },
        ],
    }
    resp = Response(
        json.dumps(payload, indent=2),
        mimetype="application/manifest+json; charset=utf-8",
    )
    resp.headers["Cache-Control"] = "public, max-age=3600"
    return resp


@pwa_bp.route("/sw.js", methods=["GET"])
def service_worker():
    """Serve conservative root-scoped service worker without browser HTTP caching."""
    version = get_asset_version()
    body = render_template("pwa/sw.js", asset_version=version)
    resp = make_response(body, 200)
    resp.headers["Content-Type"] = "application/javascript; charset=utf-8"
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    resp.headers["Service-Worker-Allowed"] = "/"
    return resp


@pwa_bp.route("/offline", methods=["GET"])
def offline():
    """Render clean offline fallback page without any stale patient/session data."""
    resp = make_response(render_template("offline.html"), 200)
    resp.headers["Cache-Control"] = "no-cache"
    return resp
