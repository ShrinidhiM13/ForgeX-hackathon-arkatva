"""Hospital Admin routes: dashboard, staff CRUD, scheduler settings, slots, reports."""

from __future__ import annotations

from datetime import timedelta

from flask import Blueprint, current_app, flash, g, redirect, render_template, request, url_for
from sqlalchemy import select

from dischargeloop.models import AppointmentSlot, SystemSetting, User
from dischargeloop.security import hash_password, roles_required
from dischargeloop.services.cache_service import (
    invalidate_patient_cache,
    invalidate_slots_cache,
    invalidate_user_cache,
)
from dischargeloop.services.heykoala_service import _resolve_public_base_url
from dischargeloop.services.scheduler_service import run_scheduler_tick
from dischargeloop.services.view_queries import load_admin_dashboard_data
from dischargeloop.timezone import ist_input_to_utc

admin_bp = Blueprint("admin", __name__, url_prefix="/admin")


@admin_bp.route("/dashboard")
@roles_required("admin")
def dashboard():
    db = current_app.extensions["db"].get_session()
    settings = current_app.extensions["settings"]
    data = load_admin_dashboard_data(db, settings)

    inbound_cfg = dict(data.get("inbound_config") or {})
    default_wh = f"{_resolve_public_base_url(settings)}/webhooks/heykoala/config"
    if not inbound_cfg.get("webhook_url") or inbound_cfg["webhook_url"].startswith(("http://localhost", "http://127.0.0.1")):
        inbound_cfg["webhook_url"] = default_wh

    return render_template(
        "dashboard/admin.html",
        user=g.current_user,
        metrics=data["metrics"],
        staff=data["staff"],
        slots=data["slots"],
        max_retries=data["max_retries"],
        retry_interval=data["retry_interval"],
        inbound_config=inbound_cfg,
    )


def _upsert_setting(db, key: str, value: str, description: str) -> None:
    row = db.get(SystemSetting, key)
    if row:
        row.setting_value = value
    else:
        db.add(SystemSetting(setting_key=key, setting_value=value, description=description))


@admin_bp.route("/inbound/configure", methods=["POST"])
@roles_required("admin")
def configure_inbound_helpline():
    db = current_app.extensions["db"].get_session()
    settings = current_app.extensions["settings"]
    hk = current_app.extensions["heykoala_client"]

    phone_number = (request.form.get("phone_number") or settings.heykoala_from_number or "").strip()
    provider = (request.form.get("provider") or "plivo").strip()
    webhook_url = (request.form.get("webhook_url") or f"{_resolve_public_base_url(settings)}/webhooks/heykoala/config").strip()
    noise_cancellation = bool(request.form.get("noise_cancellation"))
    recording_disclosure = bool(request.form.get("recording_disclosure"))
    force_new = bool(request.form.get("force_new"))

    existing_trunk = (db.get(SystemSetting, "heykoala_inbound_sip_trunk_id").setting_value if db.get(SystemSetting, "heykoala_inbound_sip_trunk_id") else "").strip()
    existing_rule = (db.get(SystemSetting, "heykoala_inbound_dispatch_rule_id").setting_value if db.get(SystemSetting, "heykoala_inbound_dispatch_rule_id") else "").strip()

    try:
        if existing_trunk and existing_rule and not force_new:
            res = hk.update_inbound(
                sip_trunk_id=existing_trunk,
                dispatch_rule_id=existing_rule,
                phone_number=phone_number,
                webhook_url=webhook_url,
                provider=provider,
                noise_cancellation=noise_cancellation,
                noise_cancellation_provider="krisp" if noise_cancellation else None,
                recording_disclosure=recording_disclosure,
            )
            action_label = "Updated"
        else:
            res = hk.configure_inbound(
                phone_number=phone_number,
                webhook_url=webhook_url,
                provider=provider,
                noise_cancellation=noise_cancellation,
                noise_cancellation_provider="krisp" if noise_cancellation else None,
                recording_disclosure=recording_disclosure,
            )
            action_label = "Configured"

        _upsert_setting(db, "heykoala_inbound_phone", phone_number, "Inbound helpline phone number")
        _upsert_setting(db, "heykoala_inbound_provider", provider, "Inbound SIP provider")
        _upsert_setting(db, "heykoala_inbound_webhook_url", webhook_url, "Inbound HeyKoala config webhook URL")
        _upsert_setting(db, "heykoala_inbound_sip_trunk_id", str(res.get("sip_trunk_id") or ""), "LiveKit inbound SIP trunk ID")
        _upsert_setting(db, "heykoala_inbound_dispatch_rule_id", str(res.get("dispatch_rule_id") or ""), "LiveKit inbound dispatch rule ID")
        _upsert_setting(db, "heykoala_inbound_noise_cancellation", "true" if noise_cancellation else "false", "Inbound noise cancellation flag")
        db.commit()
        invalidate_patient_cache()
        flash(
            f"{action_label} inbound helpline on HeyKoala ({provider}): Trunk {res.get('sip_trunk_id')}, Rule {res.get('dispatch_rule_id')}.",
            "success",
        )
    except Exception as exc:
        db.rollback()
        flash(f"HeyKoala inbound configuration failed: {exc}", "error")
    return redirect(url_for("admin.dashboard"))


@admin_bp.route("/inbound/delete", methods=["POST"])
@roles_required("admin")
def delete_inbound_helpline():
    db = current_app.extensions["db"].get_session()
    hk = current_app.extensions["heykoala_client"]
    trunk_row = db.get(SystemSetting, "heykoala_inbound_sip_trunk_id")
    rule_row = db.get(SystemSetting, "heykoala_inbound_dispatch_rule_id")
    trunk_id = (trunk_row.setting_value if trunk_row else "").strip()
    rule_id = (rule_row.setting_value if rule_row else "").strip()
    if not trunk_id or not rule_id:
        flash("No saved inbound trunk/dispatch rule to delete.", "error")
        return redirect(url_for("admin.dashboard"))
    try:
        hk.delete_inbound(sip_trunk_id=trunk_id, dispatch_rule_id=rule_id)
        if trunk_row:
            trunk_row.setting_value = ""
        if rule_row:
            rule_row.setting_value = ""
        db.commit()
        invalidate_patient_cache()
        flash("Deleted HeyKoala inbound SIP trunk & dispatch rule.", "info")
    except Exception as exc:
        db.rollback()
        flash(f"Failed to delete inbound rule: {exc}", "error")
    return redirect(url_for("admin.dashboard"))


@admin_bp.route("/users", methods=["POST"])
@roles_required("admin")
def create_user():
    db = current_app.extensions["db"].get_session()
    email = (request.form.get("email") or "").strip().lower()
    full_name = (request.form.get("full_name") or "").strip()
    role = (request.form.get("role") or "nurse").strip()
    password = request.form.get("password") or ""
    phone = (request.form.get("phone") or "").strip()
    department = (request.form.get("department") or "").strip()

    if role not in {"admin", "doctor", "nurse"} or not email or not full_name or len(password) < 6:
        flash("Provide valid name, email, role, and password (min 6 chars).", "error")
        return redirect(url_for("admin.dashboard"))

    if db.scalars(select(User).where(User.email == email)).first():
        flash(f"User {email} already exists.", "error")
        return redirect(url_for("admin.dashboard"))

    user = User(
        email=email,
        full_name=full_name,
        role=role,
        password_hash=hash_password(password),
        phone=phone or None,
        department=department or None,
        is_active=True,
    )
    db.add(user)
    db.commit()
    invalidate_patient_cache()
    flash(f"Created {role} account for {full_name}.", "success")
    return redirect(url_for("admin.dashboard"))


@admin_bp.route("/users/<int:user_id>/toggle", methods=["POST"])
@roles_required("admin")
def toggle_user(user_id: int):
    db = current_app.extensions["db"].get_session()
    user = db.get(User, user_id)
    if user and user.id != g.current_user.id:
        user.is_active = not user.is_active
        db.commit()
        invalidate_user_cache(user.id)
        invalidate_patient_cache()
        flash(f"Updated active status for {user.full_name}.", "info")
    return redirect(url_for("admin.dashboard"))


@admin_bp.route("/settings/retries", methods=["POST"])
@roles_required("admin")
def update_retry_settings():
    db = current_app.extensions["db"].get_session()
    max_retries = max(1, min(10, int(request.form.get("max_call_retries") or 3)))
    interval = max(1, min(1440, int(request.form.get("retry_interval_minutes") or 30)))

    for key, val, desc in [
        ("max_call_retries", str(max_retries), "Maximum automated outbound retry attempts"),
        ("retry_interval_minutes", str(interval), "Minutes between retry attempts"),
    ]:
        row = db.get(SystemSetting, key)
        if row:
            row.setting_value = val
        else:
            db.add(SystemSetting(setting_key=key, setting_value=val, description=desc))
    db.commit()
    invalidate_patient_cache()
    flash(f"Saved call retry policy: max {max_retries} retries every {interval} mins.", "success")
    return redirect(url_for("admin.dashboard"))


@admin_bp.route("/slots/create", methods=["POST"])
@roles_required("admin")
def create_slot():
    db = current_app.extensions["db"].get_session()
    slot_type = (request.form.get("slot_type") or "doctor").strip()
    provider_name = (request.form.get("provider_name") or "On-Duty Clinician").strip()
    location = (request.form.get("location") or "Main Hospital OPD").strip()
    start_str = (request.form.get("slot_start") or "").strip()
    duration_mins = max(15, int(request.form.get("duration_minutes") or 30))
    capacity = max(1, int(request.form.get("capacity") or 1))
    provider_id_raw = request.form.get("provider_id")
    provider_id = int(provider_id_raw) if provider_id_raw else None

    try:
        slot_start = ist_input_to_utc(start_str)
    except ValueError:
        flash("Invalid slot start date/time format.", "error")
        return redirect(url_for("admin.dashboard"))

    slot = AppointmentSlot(
        slot_type=slot_type,
        provider_id=provider_id,
        provider_name=provider_name,
        location=location,
        slot_start=slot_start,
        slot_end=slot_start + timedelta(minutes=duration_mins),
        capacity=capacity,
        booked_count=0,
        is_available=True,
    )
    db.add(slot)
    db.commit()
    invalidate_slots_cache()
    invalidate_patient_cache()
    flash("Created new appointment slot (IST).", "success")
    return redirect(url_for("admin.dashboard"))


@admin_bp.route("/scheduler/tick", methods=["POST"])
@roles_required("admin")
def trigger_scheduler_tick():
    summary = run_scheduler_tick(current_app)
    invalidate_patient_cache()
    flash(
        f"Scheduler tick executed: {summary['enqueued']} queued, {summary['dispatched']} dispatched.",
        "success",
    )
    return redirect(url_for("admin.dashboard"))
