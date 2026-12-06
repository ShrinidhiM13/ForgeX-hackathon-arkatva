"""Flask Blueprint registration helpers."""

from __future__ import annotations

from flask import Flask


def register_blueprints(app: Flask) -> None:
    """Attach all web, webhook, and REST API blueprints to the Flask app."""
    from dischargeloop.routes.admin import admin_bp
    from dischargeloop.routes.api import api_bp
    from dischargeloop.routes.auth import auth_bp
    from dischargeloop.routes.doctor import doctor_bp
    from dischargeloop.routes.nurse import nurse_bp
    from dischargeloop.routes.patients import patients_bp
    from dischargeloop.routes.pwa import pwa_bp
    from dischargeloop.routes.webhooks import webhooks_bp

    app.register_blueprint(pwa_bp)
    app.register_blueprint(auth_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(doctor_bp)
    app.register_blueprint(nurse_bp)
    app.register_blueprint(patients_bp)
    app.register_blueprint(webhooks_bp)
    app.register_blueprint(api_bp)
