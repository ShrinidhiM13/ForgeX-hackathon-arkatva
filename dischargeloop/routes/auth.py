"""Authentication routes (login, logout, role landing redirect)."""

from __future__ import annotations

from flask import Blueprint, current_app, flash, g, redirect, render_template, request, session, url_for
from sqlalchemy import select

from dischargeloop.models import User
from dischargeloop.security import ROLE_DASHBOARD_ENDPOINTS, cache_user_record, load_current_user, verify_password

auth_bp = Blueprint("auth", __name__)


@auth_bp.route("/")
def index():
    user = getattr(g, "current_user", None) or load_current_user()
    if user:
        return redirect(url_for(ROLE_DASHBOARD_ENDPOINTS.get(user.role, "patients.list_patients")))
    return render_template("landing.html")


@auth_bp.route("/overview")
def landing():
    return render_template("landing.html")


@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = (request.form.get("email") or "").strip().lower()
        password = request.form.get("password") or ""
        db = current_app.extensions["db"].get_session()
        user = db.scalars(select(User).where(User.email == email)).first()

        if user and user.is_active and verify_password(user.password_hash, password):
            session.clear()
            session["user_id"] = user.id
            session["user_role"] = user.role
            cache_user_record(user)
            next_url = request.args.get("next")
            if next_url and next_url.startswith("/"):
                return redirect(next_url)
            return redirect(url_for(ROLE_DASHBOARD_ENDPOINTS.get(user.role, "patients.list_patients")))

        flash("Invalid email or password, or account disabled.", "error")

    return render_template("auth/login.html")


@auth_bp.route("/logout", methods=["POST", "GET"])
def logout():
    session.clear()
    flash("Signed out cleanly.", "info")
    return redirect(url_for("auth.login"))
