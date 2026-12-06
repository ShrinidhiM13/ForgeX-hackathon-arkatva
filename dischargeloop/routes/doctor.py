"""Doctor routes: dashboard, discharge form/PDF ingestion, care-plan review & approval."""

from __future__ import annotations

from flask import Blueprint, abort, current_app, flash, g, redirect, render_template, request, url_for
from sqlalchemy import select
from sqlalchemy.orm import joinedload, selectinload

from dischargeloop.models import CarePlan, DischargeSummary, Patient
from dischargeloop.security import can_access_patient, roles_required
from dischargeloop.services.cache_service import invalidate_patient_cache
from dischargeloop.services.discharge_service import (
    approve_care_plan,
    create_discharge_and_generate_plan,
    update_care_plan_draft,
)
from dischargeloop.services.view_queries import load_doctor_dashboard_data

doctor_bp = Blueprint("doctor", __name__, url_prefix="/doctor")


@doctor_bp.route("/dashboard")
@roles_required("doctor", "admin")
def dashboard():
    db = current_app.extensions["db"].get_session()
    user = g.current_user
    data = load_doctor_dashboard_data(db, user.id, user.role)

    return render_template(
        "dashboard/doctor.html",
        user=user,
        patients=data["patients"],
        draft_plans=data["draft_plans"],
        appointments=data["appointments"],
    )


@doctor_bp.route("/discharge/new", methods=["GET", "POST"])
@roles_required("doctor", "admin")
def new_discharge():
    db = current_app.extensions["db"].get_session()
    user = g.current_user
    patient_stmt = select(Patient).order_by(Patient.full_name.asc())
    if user.role == "doctor":
        patient_stmt = patient_stmt.where(
            (Patient.assigned_doctor_id == user.id) | (Patient.assigned_doctor_id.is_(None))
        )
    patients = list(db.scalars(patient_stmt).all())
    selected_patient_id = request.args.get("patient_id", type=int)

    if request.method == "POST":
        patient_id = int(request.form.get("patient_id") or 0)
        patient = db.get(Patient, patient_id)
        if not patient or not can_access_patient(user, patient):
            abort(403)

        source_type = (request.form.get("source_type") or "form").strip()
        raw_text = (request.form.get("raw_text") or "").strip()
        notes = (request.form.get("notes") or "").strip()
        allow_opus = True
        uploaded_file = request.files.get("pdf_file")
        pdf_bytes = uploaded_file.read() if uploaded_file and uploaded_file.filename else None
        if pdf_bytes:
            source_type = "pdf"

        try:
            _, plan = create_discharge_and_generate_plan(
                db,
                patient_id=patient_id,
                author_id=user.id,
                settings=current_app.extensions["settings"],
                pii_redactor=current_app.extensions["pii_redactor"],
                llm_router=current_app.extensions["llm_router"],
                source_type=source_type,
                raw_text=raw_text,
                pdf_bytes=pdf_bytes,
                original_filename=uploaded_file.filename if uploaded_file else None,
                notes=notes,
                allow_opus=allow_opus,
            )
            db.commit()
            invalidate_patient_cache(
                patient.id,
                doctor_id=patient.assigned_doctor_id,
                nurse_id=patient.assigned_nurse_id,
            )
            flash("Discharge summary processed (PII-redacted) and draft care plan generated.", "success")
            return redirect(url_for("doctor.review_care_plan", care_plan_id=plan.id))
        except Exception as exc:
            db.rollback()
            flash(f"Failed to process discharge summary: {exc}", "error")

    return render_template(
        "discharge/form.html",
        user=user,
        patients=patients,
        selected_patient_id=selected_patient_id,
        care_plan=None,
        summary=None,
    )


@doctor_bp.route("/care-plans/<int:care_plan_id>", methods=["GET"])
@roles_required("doctor", "nurse", "admin")
def review_care_plan(care_plan_id: int):
    db = current_app.extensions["db"].get_session()
    plan = db.scalars(
        select(CarePlan)
        .options(joinedload(CarePlan.patient), selectinload(CarePlan.tasks))
        .where(CarePlan.id == care_plan_id)
    ).first()
    if not plan:
        abort(404)
    if not can_access_patient(g.current_user, plan.patient):
        abort(403)
    summary = db.get(DischargeSummary, plan.discharge_summary_id)
    return render_template(
        "discharge/form.html",
        user=g.current_user,
        patients=[plan.patient],
        selected_patient_id=plan.patient_id,
        care_plan=plan,
        summary=summary,
    )


def _parse_sos_form(form) -> tuple[list[str] | None, int | None, int | None]:
    if "sos_symptoms" not in form and "sos_check_interval_days" not in form and "sos_checkin_count" not in form:
        return None, None, None
    raw_sos = form.get("sos_symptoms") or ""
    sos_list = [
        item.strip()
        for chunk in raw_sos.replace("\r\n", "\n").split("\n")
        for item in chunk.split(",")
        if item.strip()
    ]
    interval_raw = (form.get("sos_check_interval_days") or "").strip()
    count_raw = (form.get("sos_checkin_count") or "").strip()
    return (
        sos_list,
        int(interval_raw) if interval_raw.isdigit() else None,
        int(count_raw) if count_raw.isdigit() else None,
    )


def _extract_task_updates_from_form(plan: CarePlan, form) -> list[dict]:
    updates = []
    for t in plan.tasks:
        title_key = f"task_title_{t.id}"
        if title_key not in form and f"task_due_{t.id}" not in form:
            continue
        rem_raw = (form.get(f"task_reminder_{t.id}") or "").strip()
        updates.append(
            {
                "id": t.id,
                "task_type": (form.get(f"task_type_{t.id}") or t.task_type).strip(),
                "title": (form.get(title_key) or t.title).strip(),
                "description": (form.get(f"task_desc_{t.id}") or "").strip(),
                "due_at_ist": (form.get(f"task_due_{t.id}") or "").strip(),
                "reminder_hours_before": int(rem_raw) if rem_raw.isdigit() else t.reminder_hours_before,
                "requires_call": f"task_requires_call_{t.id}" in form,
            }
        )
    return updates


@doctor_bp.route("/care-plans/<int:care_plan_id>/edit", methods=["POST"])
@roles_required("doctor", "nurse", "admin")
def edit_plan_view(care_plan_id: int):
    db = current_app.extensions["db"].get_session()
    plan = db.scalars(select(CarePlan).options(selectinload(CarePlan.tasks)).where(CarePlan.id == care_plan_id)).first()
    if not plan:
        abort(404)
    if not can_access_patient(g.current_user, plan.patient):
        abort(403)

    try:
        sos_list, interval_days, checkin_count = _parse_sos_form(request.form)
        update_care_plan_draft(
            db,
            care_plan_id=care_plan_id,
            title=request.form.get("care_plan_title"),
            summary=request.form.get("care_plan_summary"),
            task_updates=_extract_task_updates_from_form(plan, request.form),
            sos_symptoms=sos_list,
            sos_check_interval_days=interval_days,
            sos_checkin_count=checkin_count,
            actor_user_id=g.current_user.id,
        )
        db.commit()
        flash("Care plan changes saved cleanly.", "success")
    except Exception as exc:
        db.rollback()
        flash(f"Failed to update care plan: {exc}", "error")
    return redirect(url_for("doctor.review_care_plan", care_plan_id=care_plan_id))


@doctor_bp.route("/care-plans/<int:care_plan_id>/sos-refresh", methods=["POST"])
@roles_required("doctor", "nurse", "admin")
def refresh_plan_sos_view(care_plan_id: int):
    db = current_app.extensions["db"].get_session()
    plan = db.scalars(select(CarePlan).options(selectinload(CarePlan.tasks)).where(CarePlan.id == care_plan_id)).first()
    if not plan:
        abort(404)
    if not can_access_patient(g.current_user, plan.patient):
        abort(403)

    try:
        sos_list, interval_days, checkin_count = _parse_sos_form(request.form)
        update_care_plan_draft(
            db,
            care_plan_id=care_plan_id,
            title=request.form.get("care_plan_title"),
            summary=request.form.get("care_plan_summary"),
            task_updates=_extract_task_updates_from_form(plan, request.form),
            sos_symptoms=sos_list,
            sos_check_interval_days=interval_days,
            sos_checkin_count=checkin_count,
            regenerate_sos_tasks=True,
            actor_user_id=g.current_user.id,
        )
        db.commit()
        flash("Periodic SOS & symptom check-in schedule updated cleanly.", "success")
    except Exception as exc:
        db.rollback()
        flash(f"Failed to refresh SOS check-ins: {exc}", "error")
    return redirect(url_for("doctor.review_care_plan", care_plan_id=care_plan_id))


@doctor_bp.route("/care-plans/<int:care_plan_id>/tasks/add", methods=["POST"])
@roles_required("doctor", "nurse", "admin")
def add_plan_task_view(care_plan_id: int):
    db = current_app.extensions["db"].get_session()
    plan = db.get(CarePlan, care_plan_id)
    if not plan:
        abort(404)
    if not can_access_patient(g.current_user, plan.patient):
        abort(403)

    rem_raw = (request.form.get("reminder_hours_before") or "24").strip()
    try:
        update_care_plan_draft(
            db,
            care_plan_id=care_plan_id,
            new_task={
                "task_type": (request.form.get("task_type") or "follow_up").strip(),
                "title": (request.form.get("title") or "").strip(),
                "description": (request.form.get("description") or "").strip(),
                "due_at_ist": (request.form.get("due_at") or "").strip(),
                "reminder_hours_before": int(rem_raw) if rem_raw.isdigit() else 24,
                "requires_call": bool(request.form.get("requires_call")),
            },
            actor_user_id=g.current_user.id,
        )
        db.commit()
        flash("Added follow-up task to care plan.", "success")
    except Exception as exc:
        db.rollback()
        flash(f"Failed to add task: {exc}", "error")
    return redirect(url_for("doctor.review_care_plan", care_plan_id=care_plan_id))


@doctor_bp.route("/care-plans/<int:care_plan_id>/tasks/<int:task_id>/delete", methods=["POST"])
@roles_required("doctor", "nurse", "admin")
def delete_plan_task_view(care_plan_id: int, task_id: int):
    db = current_app.extensions["db"].get_session()
    plan = db.scalars(select(CarePlan).options(selectinload(CarePlan.tasks)).where(CarePlan.id == care_plan_id)).first()
    if not plan:
        abort(404)
    if not can_access_patient(g.current_user, plan.patient):
        abort(403)

    try:
        update_care_plan_draft(
            db,
            care_plan_id=care_plan_id,
            remove_task_id=task_id,
            actor_user_id=g.current_user.id,
        )
        db.commit()
        flash("Removed task from draft care plan.", "info")
    except Exception as exc:
        db.rollback()
        flash(f"Could not remove task: {exc}", "error")
    return redirect(url_for("doctor.review_care_plan", care_plan_id=care_plan_id))


@doctor_bp.route("/care-plans/<int:care_plan_id>/approve", methods=["POST"])
@roles_required("doctor", "nurse", "admin")
def approve_plan_view(care_plan_id: int):
    db = current_app.extensions["db"].get_session()
    plan = db.scalars(select(CarePlan).options(selectinload(CarePlan.tasks)).where(CarePlan.id == care_plan_id)).first()
    if not plan:
        abort(404)
    if not can_access_patient(g.current_user, plan.patient):
        abort(403)

    task_updates = _extract_task_updates_from_form(plan, request.form)
    sos_list, interval_days, checkin_count = _parse_sos_form(request.form)
    if (
        task_updates
        or sos_list is not None
        or "care_plan_title" in request.form
        or "care_plan_summary" in request.form
    ):
        update_care_plan_draft(
            db,
            care_plan_id=care_plan_id,
            title=request.form.get("care_plan_title"),
            summary=request.form.get("care_plan_summary"),
            task_updates=task_updates,
            sos_symptoms=sos_list,
            sos_check_interval_days=interval_days,
            sos_checkin_count=checkin_count,
            actor_user_id=g.current_user.id,
        )

    task_ids = [int(tid) for tid in request.form.getlist("approved_task_ids") if tid.isdigit()]
    approved_ids = task_ids if task_ids else None
    _, scheduled_calls = approve_care_plan(
        db,
        care_plan_id=care_plan_id,
        approver_id=g.current_user.id,
        settings=current_app.extensions["settings"],
        redis_store=current_app.extensions["redis_store"],
        approved_task_ids=approved_ids,
    )
    db.commit()
    invalidate_patient_cache(
        plan.patient_id,
        doctor_id=plan.patient.assigned_doctor_id if plan.patient else None,
        nurse_id=plan.patient.assigned_nurse_id if plan.patient else None,
    )
    flash(
        f"Care plan approved. Auto-scheduled {len(scheduled_calls)} outbound English reminder calls.",
        "success",
    )
    return redirect(url_for("patients.patient_detail", patient_id=plan.patient_id))
