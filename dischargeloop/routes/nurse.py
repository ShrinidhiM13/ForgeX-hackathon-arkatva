"""Nurse dashboard, task status updates, call transcript review, and escalation handling."""

from __future__ import annotations

from flask import Blueprint, abort, current_app, flash, g, redirect, render_template, request, url_for
from sqlalchemy import select
from sqlalchemy.orm import joinedload

from dischargeloop.models import CarePlanTask, Escalation, User, utcnow
from dischargeloop.security import can_access_patient, roles_required
from dischargeloop.services.cache_service import get_or_set_cache, invalidate_patient_cache
from dischargeloop.services.escalation_service import update_escalation
from dischargeloop.services.timeline_service import log_timeline_event
from dischargeloop.services.view_queries import load_nurse_dashboard_data, serialize_escalation

nurse_bp = Blueprint("nurse", __name__, url_prefix="/nurse")


@nurse_bp.route("/dashboard")
@roles_required("nurse", "admin")
def dashboard():
    db = current_app.extensions["db"].get_session()
    user = g.current_user
    data = load_nurse_dashboard_data(db, user.id, user.role)

    return render_template(
        "dashboard/nurse.html",
        user=user,
        patients=data["patients"],
        missed_tasks=data["missed_tasks"],
        upcoming_tasks=data["upcoming_tasks"],
        failed_calls=data["failed_calls"],
        recent_transcripts=data["recent_transcripts"],
        escalations=data["escalations"],
        nurses=data["nurses"],
    )


@nurse_bp.route("/escalations")
@roles_required("nurse", "doctor", "admin")
def escalations_index():
    db = current_app.extensions["db"].get_session()
    user = g.current_user
    cache_key = f"cache:escalations:nurse:{user.id}" if user.role == "nurse" else "cache:escalations:admin"

    def _fetch() -> dict:
        stmt = (
            select(Escalation)
            .options(joinedload(Escalation.patient))
            .order_by(Escalation.status.asc(), Escalation.created_at.desc())
        )
        if user.role == "nurse":
            stmt = stmt.where(
                (Escalation.assigned_nurse_id == user.id) | (Escalation.assigned_nurse_id.is_(None))
            )
        escalations = [serialize_escalation(e) for e in db.scalars(stmt).all()]
        nurses = [
            {"id": n.id, "full_name": n.full_name}
            for n in db.scalars(select(User).where(User.role == "nurse", User.is_active.is_(True))).all()
        ]
        return {"escalations": escalations, "nurses": nurses}

    data = get_or_set_cache(cache_key, 180, _fetch)
    return render_template(
        "escalations/index.html",
        user=user,
        escalations=data["escalations"],
        nurses=data["nurses"],
    )


@nurse_bp.route("/escalations/<int:escalation_id>/update", methods=["POST"])
@roles_required("nurse", "admin")
def update_escalation_view(escalation_id: int):
    db = current_app.extensions["db"].get_session()
    esc = db.get(Escalation, escalation_id)
    if not esc:
        abort(404)
    if not can_access_patient(g.current_user, esc.patient):
        abort(403)

    status = (request.form.get("status") or "").strip() or None
    assigned_raw = request.form.get("assigned_nurse_id")
    assigned_nurse_id = int(assigned_raw) if assigned_raw and assigned_raw.isdigit() else None
    resolution_notes = (request.form.get("resolution_notes") or "").strip() or None

    update_escalation(
        db,
        escalation_id=escalation_id,
        status=status,
        assigned_nurse_id=assigned_nurse_id,
        resolution_notes=resolution_notes,
        actor_user_id=g.current_user.id,
    )
    db.commit()
    invalidate_patient_cache(
        esc.patient_id,
        doctor_id=esc.patient.assigned_doctor_id if esc.patient else None,
        nurse_id=esc.patient.assigned_nurse_id if esc.patient else None,
    )
    flash(f"Updated escalation #{escalation_id}.", "success")
    return redirect(request.referrer or url_for("nurse.dashboard"))


@nurse_bp.route("/tasks/<int:task_id>/status", methods=["POST"])
@roles_required("nurse", "doctor", "admin")
def update_task_status(task_id: int):
    db = current_app.extensions["db"].get_session()
    task = db.get(CarePlanTask, task_id)
    if not task:
        abort(404)
    if not can_access_patient(g.current_user, task.patient):
        abort(403)

    new_status = (request.form.get("status") or "").strip()
    if new_status not in {"upcoming", "scheduled", "confirmed", "completed", "missed", "cancelled"}:
        flash("Invalid task status.", "error")
        return redirect(request.referrer or url_for("nurse.dashboard"))

    task.status = new_status
    if new_status == "completed":
        task.completed_at = utcnow()
        event_type = "task_completed"
    elif new_status == "missed":
        event_type = "task_missed"
    else:
        event_type = "task_upcoming"

    log_timeline_event(
        db,
        patient_id=task.patient_id,
        event_type=event_type,
        title=f"Task marked {new_status}: {task.title}",
        description=f"Updated by {g.current_user.full_name} ({g.current_user.role}).",
        related_entity_type="care_plan_task",
        related_entity_id=task.id,
        actor_user_id=g.current_user.id,
    )
    db.commit()
    invalidate_patient_cache(
        task.patient_id,
        doctor_id=task.patient.assigned_doctor_id if task.patient else None,
        nurse_id=task.patient.assigned_nurse_id if task.patient else None,
    )
    flash(f"Task '{task.title}' marked {new_status}.", "success")
    return redirect(request.referrer or url_for("nurse.dashboard"))
