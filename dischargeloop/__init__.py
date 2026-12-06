"""Flask application factory wiring DB, Redis, AI, HeyKoala, MCP, and APScheduler."""

from __future__ import annotations

import atexit
import gzip
from typing import Any

from flask import Flask, g, render_template, request

from dischargeloop.build_info import get_build_info
from dischargeloop.config import Settings, load_settings
from dischargeloop.db import DatabaseManager
from dischargeloop.navigation import build_navigation_for_user, user_initials
from dischargeloop.routes import register_blueprints
from dischargeloop.routes.pwa import get_asset_version
from dischargeloop.security import load_current_user
from dischargeloop.timezone import format_ist, format_ist_date, format_ist_input, format_ist_short, now_ist
from dischargeloop.services.cloudinary_service import CloudinaryAudioStorage
from dischargeloop.services.heykoala_service import HeyKoalaClient
from dischargeloop.services.llm_router import LLMRouter
from dischargeloop.services.mcp_tools import LazyMCPServer
from dischargeloop.services.pii_redactor import PIIRedactor
from dischargeloop.services.redis_store import RedisStore
from dischargeloop.services.scheduler_service import start_background_scheduler


def create_app(
    settings_override: Settings | None = None,
    *,
    redis_store_override: RedisStore | None = None,
    llm_mock_handler: Any = None,
    heykoala_client_override: HeyKoalaClient | None = None,
    cloudinary_storage_override: CloudinaryAudioStorage | None = None,
) -> Flask:
    """Create and configure the DischargeLoop Flask application."""
    settings = settings_override or load_settings()

    app = Flask(
        __name__,
        template_folder="templates",
        static_folder="static",
    )
    app.secret_key = settings.secret_key
    app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024  # 16 MB PDF upload cap
    app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 3600

    db_manager = DatabaseManager(settings.database_url)
    redis_store = redis_store_override or RedisStore(
        redis_uri=settings.redis_uri,
        allowed_prefixes=settings.redis_allowed_prefixes,
    )
    pii_redactor = PIIRedactor(redis_store=redis_store)
    llm_router = LLMRouter(
        settings=settings,
        redis_store=redis_store,
        mock_handler=llm_mock_handler,
    )
    heykoala_client = heykoala_client_override or HeyKoalaClient(settings=settings)
    cloudinary_storage = cloudinary_storage_override or CloudinaryAudioStorage(settings=settings)

    app.extensions["settings"] = settings
    app.extensions["db"] = db_manager
    app.extensions["redis_store"] = redis_store
    app.extensions["pii_redactor"] = pii_redactor
    app.extensions["llm_router"] = llm_router
    app.extensions["heykoala_client"] = heykoala_client
    app.extensions["cloudinary_storage"] = cloudinary_storage

    app.extensions["mcp_server"] = LazyMCPServer(lambda: db_manager)
    register_blueprints(app)

    app.jinja_env.filters["ist"] = format_ist
    app.jinja_env.filters["ist_short"] = format_ist_short
    app.jinja_env.filters["ist_date"] = format_ist_date
    app.jinja_env.filters["ist_input"] = format_ist_input
    app.jinja_env.globals["asset_version"] = get_asset_version()

    @app.before_request
    def _load_user():
        if (
            request.path.startswith("/static/")
            or request.path.startswith("/webhooks/")
            or request.path in {"/api/health", "/manifest.webmanifest", "/sw.js", "/offline"}
        ):
            g.current_user = None
            return
        load_current_user()

    @app.after_request
    def _compress_response(response):
        if (
            response.status_code == 200
            and not response.direct_passthrough
            and "gzip" in request.headers.get("Accept-Encoding", "").lower()
            and "Content-Encoding" not in response.headers
            and response.mimetype
            in {
                "text/html",
                "application/json",
                "text/css",
                "application/javascript",
                "text/javascript",
                "image/svg+xml",
                "application/manifest+json",
            }
        ):
            raw = response.get_data()
            if len(raw) > 512:
                response.set_data(gzip.compress(raw, compresslevel=5))
                response.headers["Content-Encoding"] = "gzip"
                response.headers["Vary"] = "Accept-Encoding"
                response.headers["Content-Length"] = str(len(response.get_data()))
        return response

    @app.context_processor
    def _inject_globals():
        user = getattr(g, "current_user", None)
        return {
            "current_user": user,
            "current_user_initials": user_initials(getattr(user, "full_name", None)) if user else "",
            "navigation_sections": build_navigation_for_user(user, request.endpoint),
            "now_ist_str": format_ist(now_ist()),
            "asset_version": get_asset_version(),
            "build_info": get_build_info(),
        }

    @app.teardown_appcontext
    def _cleanup_session(_exc=None):
        db_manager.remove_session()

    @app.errorhandler(403)
    def _forbidden(_err):
        return render_template("auth/error.html", code=403, message="Access denied for your role."), 403

    @app.errorhandler(404)
    def _not_found(_err):
        return render_template("auth/error.html", code=404, message="Requested record was not found."), 404

    scheduler = start_background_scheduler(app)
    app.extensions["scheduler"] = scheduler
    if scheduler is not None:
        atexit.register(lambda: scheduler.shutdown(wait=False) if scheduler.running else None)

    return app
