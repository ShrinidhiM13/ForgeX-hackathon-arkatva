"""Patient registry, caregiver management, care timeline, appointments, and calls."""

from __future__ import annotations

import os
import uuid
from datetime import date
from pathlib import Path

from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    flash,
    g,
    redirect,
    render_template,
    request,
    stream_with_context,
    url_for,
)
from sqlalchemy import select
from sqlalchemy.orm import joinedload, selectinload
from werkzeug.utils import secure_filename

from dischargeloop.models import (
    Appointment,
    Caregiver,
    Patient,
    User,
    VoiceCall,
    utcnow,
)
from dischargeloop.security import can_access_patient, login_required, roles_required
from dischargeloop.services.appointment_service import (
    book_appointment,
    cancel_appointment,
    find_available_slots,
    reschedule_appointment,
)
from dischargeloop.services.cache_service import (
    get_or_set_cache,
    invalidate_patient_cache,
    invalidate_slots_cache,
)
from dischargeloop.services.cloudinary_service import CloudinaryAudioStorage
from dischargeloop.services.discharge_service import (
    get_patient_sos_context,
    mark_patient_cured_and_stop,
    reactivate_patient_monitoring,
)
from dischargeloop.services.heykoala_service import build_english_call_script
from dischargeloop.services.scheduler_service import (
    dispatch_single_call,
    sync_call_recording_and_transcript,
    trigger_immediate_patient_call,
)
from dischargeloop.services.timeline_service import log_timeline_event
from dischargeloop.services.view_queries import (
    load_patient_detail_data,
    serialize_appointment,
    serialize_call,
    serialize_patient,
)
from dischargeloop.timezone import format_ist, ist_input_to_utc, today_ist

patients_bp = Blueprint("patients", __name__)


@patients_bp.route("/patients", methods=["GET", "POST"])
@login_required
def list_patients():
    db = current_app.extensions["db"].get_session()
    user = g.current_user

    if request.method == "POST":
        if user.role not in {"admin", "doctor", "nurse"}:
            abort(403)
        mrn = (request.form.get("mrn") or f"MRN-{uuid.uuid4().hex[:6].upper()}").strip()
        full_name = (request.form.get("full_name") or "").strip()
        phone = (request.form.get("phone") or "").strip()
        if not full_name or not phone:
            flash("Patient full name and phone number are required.", "error")
            return redirect(url_for("patients.list_patients"))

        dob_raw = (request.form.get("date_of_birth") or "").strip()
        disch_raw = (request.form.get("discharge_date") or "").strip()
        doc_raw = request.form.get("assigned_doctor_id")
        nurse_raw = request.form.get("assigned_nurse_id")

        patient = Patient(
            mrn=mrn,
            full_name=full_name,
            phone=phone,
            email=(request.form.get("email") or "").strip() or None,
            gender=(request.form.get("gender") or "").strip() or None,
            address=(request.form.get("address") or "").strip() or None,
            blood_group=(request.form.get("blood_group") or "").strip() or None,
            primary_diagnosis=(request.form.get("primary_diagnosis") or "").strip() or None,
            date_of_birth=date.fromisoformat(dob_raw) if dob_raw else None,
            discharge_date=date.fromisoformat(disch_raw) if disch_raw else today_ist(),
            assigned_doctor_id=int(doc_raw) if doc_raw and doc_raw.isdigit() else (user.id if user.role == "doctor" else None),
            assigned_nurse_id=int(nurse_raw) if nurse_raw and nurse_raw.isdigit() else (user.id if user.role == "nurse" else None),
            status="active",
        )
        db.add(patient)
        db.flush()

        cg_name = (request.form.get("caregiver_name") or "").strip()
        cg_phone = (request.form.get("caregiver_phone") or "").strip()
        if cg_name and cg_phone:
            db.add(
                Caregiver(
                    patient_id=patient.id,
                    full_name=cg_name,
                    relationship_label=(request.form.get("caregiver_relationship") or "Family").strip(),
                    phone=cg_phone,
                    is_primary=True,
                    preferred_for_calls=bool(request.form.get("prefer_caregiver_calls")),
                )
            )

        log_timeline_event(
            db,
            patient_id=patient.id,
            event_type="task_upcoming",
            title=f"Patient registered: {patient.full_name} ({patient.mrn})",
            description=f"Primary diagnosis: {patient.primary_diagnosis or 'Not specified'}.",
            related_entity_type="patient",
            related_entity_id=patient.id,
            actor_user_id=user.id,
        )
        db.commit()
        invalidate_patient_cache(
            patient.id,
            doctor_id=patient.assigned_doctor_id,
            nurse_id=patient.assigned_nurse_id,
        )
        flash(f"Registered patient {patient.full_name}.", "success")
        return redirect(url_for("patients.patient_detail", patient_id=patient.id))

    cache_key = f"cache:patients:list:{user.role}:{user.id}" if user.role in {"doctor", "nurse"} else "cache:patients:list:admin"

    def _fetch() -> dict:
        stmt = (
            select(Patient)
            .options(joinedload(Patient.assigned_doctor), joinedload(Patient.assigned_nurse))
            .order_by(Patient.created_at.desc())
        )
        if user.role == "doctor":
            stmt = stmt.where((Patient.assigned_doctor_id == user.id) | (Patient.assigned_doctor_id.is_(None)))
        elif user.role == "nurse":
            stmt = stmt.where((Patient.assigned_nurse_id == user.id) | (Patient.assigned_nurse_id.is_(None)))
        patients = [serialize_patient(p) for p in db.scalars(stmt).unique().all()]
        doctors = [
            {"id": u.id, "full_name": u.full_name}
            for u in db.scalars(select(User).where(User.role == "doctor", User.is_active.is_(True))).all()
        ]
        nurses = [
            {"id": u.id, "full_name": u.full_name}
            for u in db.scalars(select(User).where(User.role == "nurse", User.is_active.is_(True))).all()
        ]
        return {"patients": patients, "doctors": doctors, "nurses": nurses}

    data = get_or_set_cache(cache_key, 180, _fetch)
    return render_template(
        "patients/list.html",
        user=user,
        patients=data["patients"],
        doctors=data["doctors"],
        nurses=data["nurses"],
    )


@patients_bp.route("/patients/<int:patient_id>")
@login_required
def patient_detail(patient_id: int):
    db = current_app.extensions["db"].get_session()
    data = load_patient_detail_data(db, patient_id)
    if not data:
        abort(404)
    if not can_access_patient(g.current_user, data["patient"]):
        abort(403)

    return render_template(
        "patients/detail.html",
        user=g.current_user,
        patient=data["patient"],
        care_plans=data["care_plans"],
        appointments=data["appointments"],
        calls=data["calls"],
        escalations=data["escalations"],
        timeline=data["timeline"],
        slots=data["slots"],
    )


@patients_bp.route("/patients/<int:patient_id>/mark-cured", methods=["POST"])
@roles_required("admin", "doctor", "nurse")
def mark_patient_cured_view(patient_id: int):
    db = current_app.extensions["db"].get_session()
    patient = db.get(Patient, patient_id)
    if not patient:
        abort(404)
    if not can_access_patient(g.current_user, patient):
        abort(403)

    note = (request.form.get("note") or "").strip() or None
    try:
        counts = mark_patient_cured_and_stop(
            db,
            patient_id=patient_id,
            actor_user_id=g.current_user.id,
            note=note,
        )
        db.commit()
        flash(
            f"Marked {patient.full_name} as cured & done — stopped {counts['stopped_calls']} calls, "
            f"closed {counts['closed_tasks']} tasks, resolved {counts['resolved_escalations']} escalations.",
            "success",
        )
    except Exception as exc:
        db.rollback()
        flash(f"Failed to mark patient cured: {exc}", "error")
    return redirect(request.referrer or url_for("patients.patient_detail", patient_id=patient_id))


@patients_bp.route("/patients/<int:patient_id>/reactivate", methods=["POST"])
@roles_required("admin", "doctor", "nurse")
def reactivate_patient_view(patient_id: int):
    db = current_app.extensions["db"].get_session()
    patient = db.get(Patient, patient_id)
    if not patient:
        abort(404)
    if not can_access_patient(g.current_user, patient):
        abort(403)

    try:
        reactivate_patient_monitoring(db, patient_id=patient_id, actor_user_id=g.current_user.id)
        db.commit()
        flash(f"Reactivated follow-up monitoring for {patient.full_name}.", "info")
    except Exception as exc:
        db.rollback()
        flash(f"Failed to reactivate patient: {exc}", "error")
    return redirect(request.referrer or url_for("patients.patient_detail", patient_id=patient_id))


@patients_bp.route("/patients/<int:patient_id>/caregivers", methods=["POST"])
@login_required
def add_caregiver(patient_id: int):
    db = current_app.extensions["db"].get_session()
    patient = db.get(Patient, patient_id)
    if not patient:
        abort(404)
    if not can_access_patient(g.current_user, patient):
        abort(403)

    full_name = (request.form.get("full_name") or "").strip()
    phone = (request.form.get("phone") or "").strip()
    if not full_name or not phone:
        flash("Caregiver name and phone are required.", "error")
        return redirect(url_for("patients.patient_detail", patient_id=patient_id))

    db.add(
        Caregiver(
            patient_id=patient_id,
            full_name=full_name,
            relationship_label=(request.form.get("relationship") or "Family").strip(),
            phone=phone,
            email=(request.form.get("email") or "").strip() or None,
            is_primary=bool(request.form.get("is_primary")),
            preferred_for_calls=bool(request.form.get("preferred_for_calls")),
        )
    )
    db.commit()
    invalidate_patient_cache(
        patient_id,
        doctor_id=patient.assigned_doctor_id,
        nurse_id=patient.assigned_nurse_id,
    )
    flash(f"Added caregiver {full_name}.", "success")
    return redirect(url_for("patients.patient_detail", patient_id=patient_id))


@patients_bp.route("/appointments", methods=["GET", "POST"])
@login_required
def appointments_index():
    db = current_app.extensions["db"].get_session()
    user = g.current_user

    if request.method == "POST":
        patient_id = int(request.form.get("patient_id") or 0)
        patient = db.get(Patient, patient_id)
        if not patient or not can_access_patient(user, patient):
            abort(403)

        slot_raw = request.form.get("slot_id")
        slot_id = int(slot_raw) if slot_raw and slot_raw.isdigit() else None
        appt_type = (request.form.get("appointment_type") or "doctor").strip()
        start_raw = (request.form.get("scheduled_start") or "").strip()

        try:
            scheduled_start = ist_input_to_utc(start_raw) if start_raw else None
            appt = book_appointment(
                db,
                patient_id=patient_id,
                appointment_type=appt_type,
                slot_id=slot_id,
                scheduled_start=scheduled_start,
                booking_source="manual",
                actor_user_id=user.id,
                notes=(request.form.get("notes") or "").strip() or None,
            )
            db.commit()
            invalidate_slots_cache()
            invalidate_patient_cache(
                patient_id,
                doctor_id=patient.assigned_doctor_id,
                nurse_id=patient.assigned_nurse_id,
            )
            flash(f"Appointment booked ({appt.confirmation_code}).", "success")
        except Exception as exc:
            db.rollback()
            flash(f"Booking failed: {exc}", "error")
        return redirect(request.referrer or url_for("patients.appointments_index"))

    cache_key = f"cache:appointments:{user.role}:{user.id}" if user.role in {"doctor", "nurse"} else "cache:appointments:admin"

    def _fetch() -> dict:
        patient_stmt = select(Patient).order_by(Patient.full_name.asc())
        if user.role == "doctor":
            patient_stmt = patient_stmt.where((Patient.assigned_doctor_id == user.id) | (Patient.assigned_doctor_id.is_(None)))
        elif user.role == "nurse":
            patient_stmt = patient_stmt.where((Patient.assigned_nurse_id == user.id) | (Patient.assigned_nurse_id.is_(None)))

        p_objs = list(db.scalars(patient_stmt).all())
        p_ids = [p.id for p in p_objs]
        appts = (
            list(
                db.scalars(
                    select(Appointment)
                    .options(joinedload(Appointment.patient))
                    .where(Appointment.patient_id.in_(p_ids))
                    .order_by(Appointment.scheduled_start.asc())
                ).all()
            )
            if p_ids
            else []
        )
        slots = [s.to_dict() for s in find_available_slots(db, limit=30)]
        return {
            "patients": [serialize_patient(p) for p in p_objs],
            "appointments": [serialize_appointment(a) for a in appts],
            "slots": slots,
        }

    data = get_or_set_cache(cache_key, 180, _fetch)
    return render_template(
        "appointments/index.html",
        user=user,
        patients=data["patients"],
        appointments=data["appointments"],
        slots=data["slots"],
    )


@patients_bp.route("/appointments/<int:appointment_id>/reschedule", methods=["POST"])
@login_required
def reschedule_appointment_view(appointment_id: int):
    db = current_app.extensions["db"].get_session()
    appt = db.get(Appointment, appointment_id)
    if not appt:
        abort(404)
    if not can_access_patient(g.current_user, appt.patient):
        abort(403)

    slot_raw = request.form.get("new_slot_id")
    new_slot_id = int(slot_raw) if slot_raw and slot_raw.isdigit() else None
    start_raw = (request.form.get("new_start") or "").strip()

    try:
        new_start = ist_input_to_utc(start_raw) if start_raw else None
        reschedule_appointment(
            db,
            appointment_id=appointment_id,
            new_slot_id=new_slot_id,
            new_start=new_start,
            actor_user_id=g.current_user.id,
            reason=(request.form.get("reason") or "Staff rescheduled").strip(),
        )
        db.commit()
        invalidate_slots_cache()
        invalidate_patient_cache(
            appt.patient_id,
            doctor_id=appt.patient.assigned_doctor_id if appt.patient else None,
            nurse_id=appt.patient.assigned_nurse_id if appt.patient else None,
        )
        flash("Appointment rescheduled (IST).", "success")
    except Exception as exc:
        db.rollback()
        flash(f"Reschedule failed: {exc}", "error")
    return redirect(request.referrer or url_for("patients.appointments_index"))


@patients_bp.route("/appointments/<int:appointment_id>/cancel", methods=["POST"])
@login_required
def cancel_appointment_view(appointment_id: int):
    db = current_app.extensions["db"].get_session()
    appt = db.get(Appointment, appointment_id)
    if not appt:
        abort(404)
    if not can_access_patient(g.current_user, appt.patient):
        abort(403)

    cancel_appointment(db, appointment_id=appointment_id, actor_user_id=g.current_user.id, reason="Cancelled via portal")
    db.commit()
    invalidate_slots_cache()
    invalidate_patient_cache(
        appt.patient_id,
        doctor_id=appt.patient.assigned_doctor_id if appt.patient else None,
        nurse_id=appt.patient.assigned_nurse_id if appt.patient else None,
    )
    flash("Appointment cancelled.", "info")
    return redirect(request.referrer or url_for("patients.appointments_index"))


@patients_bp.route("/calls")
@login_required
def calls_index():
    db = current_app.extensions["db"].get_session()
    user = g.current_user
    cache_key = f"cache:calls:{user.role}:{user.id}" if user.role in {"doctor", "nurse"} else "cache:calls:admin"

    def _fetch() -> list[dict]:
        rows = list(
            db.scalars(
                select(VoiceCall)
                .options(joinedload(VoiceCall.patient), joinedload(VoiceCall.attempts))
                .order_by(VoiceCall.created_at.desc())
                .limit(50)
            ).unique().all()
        )
        if user.role in {"doctor", "nurse"}:
            rows = [c for c in rows if can_access_patient(user, c.patient)]
        return [serialize_call(c, include_attempts=True) for c in rows]

    calls = get_or_set_cache(cache_key, 180, _fetch)
    return render_template("calls/index.html", user=user, calls=calls)


@patients_bp.route("/calls/<int:call_id>/edit", methods=["POST"])
@roles_required("admin", "doctor", "nurse")
def edit_call_view(call_id: int):
    db = current_app.extensions["db"].get_session()
    call = db.get(VoiceCall, call_id)
    if not call:
        abort(404)
    if not can_access_patient(g.current_user, call.patient):
        abort(403)
    if call.status in {"completed", "exhausted"}:
        flash("Completed or exhausted calls cannot be rescheduled.", "error")
        return redirect(request.referrer or url_for("patients.calls_index"))

    try:
        sched_raw = (request.form.get("scheduled_for") or "").strip()
        if sched_raw:
            new_dt = ist_input_to_utc(sched_raw)
            call.scheduled_for = new_dt
            if call.status == "retry_scheduled":
                call.next_retry_at = new_dt
                call.status = "scheduled"

        phone = (request.form.get("to_number") or "").replace(" ", "").strip()
        if phone:
            call.to_number = phone

        rec_type = (request.form.get("recipient_type") or "").strip()
        if rec_type in {"patient", "caregiver"}:
            call.recipient_type = rec_type

        purpose = (request.form.get("call_purpose") or "").strip()
        if purpose in {"appointment_reminder", "lab_reminder", "dressing_reminder", "follow_up", "sos_check_in"}:
            call.call_purpose = purpose

        retries_raw = (request.form.get("max_retries") or "").strip()
        if retries_raw.isdigit():
            call.max_retries = max(1, min(10, int(retries_raw)))

        script = (request.form.get("ai_script") or "").strip()
        if script:
            call.ai_script = script
        else:
            sos_symptoms, _ = get_patient_sos_context(db, call.patient_id)
            call.ai_script = build_english_call_script(
                patient=call.patient,
                recipient_type=call.recipient_type,
                call_purpose=call.call_purpose,
                task=call.task,
                appointment=call.appointment,
                sos_symptoms=sos_symptoms,
            )

        log_timeline_event(
            db,
            patient_id=call.patient_id,
            event_type="call_scheduled",
            title=f"Voice call #{call.id} updated",
            description=f"Scheduled for {format_ist(call.scheduled_for)} to {call.to_number} ({call.recipient_type}).",
            related_entity_type="voice_call",
            related_entity_id=call.id,
            actor_user_id=g.current_user.id,
        )
        db.commit()
        invalidate_patient_cache(
            call.patient_id,
            doctor_id=call.patient.assigned_doctor_id if call.patient else None,
            nurse_id=call.patient.assigned_nurse_id if call.patient else None,
        )
        flash(f"Updated Call #{call.id} schedule ({format_ist(call.scheduled_for)}).", "success")
    except Exception as exc:
        db.rollback()
        flash(f"Failed to update Call #{call_id}: {exc}", "error")
    return redirect(request.referrer or url_for("patients.calls_index"))


@patients_bp.route("/calls/<int:call_id>/dispatch", methods=["POST"])
@roles_required("admin", "doctor", "nurse")
def dispatch_call_now(call_id: int):
    db = current_app.extensions["db"].get_session()
    call = db.get(VoiceCall, call_id)
    if not call:
        abort(404)
    if not can_access_patient(g.current_user, call.patient):
        abort(403)

    dispatch_single_call(
        db,
        voice_call=call,
        settings=current_app.extensions["settings"],
        heykoala_client=current_app.extensions["heykoala_client"],
        llm_router=current_app.extensions["llm_router"],
        pii_redactor=current_app.extensions["pii_redactor"],
    )
    db.commit()
    invalidate_patient_cache(
        call.patient_id,
        doctor_id=call.patient.assigned_doctor_id if call.patient else None,
        nurse_id=call.patient.assigned_nurse_id if call.patient else None,
    )
    flash(f"Call #{call.id} status: {call.status}.", "info")
    return redirect(request.referrer or url_for("patients.calls_index"))


def stream_call_recording_response(call: VoiceCall) -> Response | None:
    """Build a range-capable private audio stream response for an authorized call recording."""
    if not call.recording_url:
        return None
    storage: CloudinaryAudioStorage = current_app.extensions.get("cloudinary_storage") or CloudinaryAudioStorage(
        current_app.extensions["settings"]
    )
    upstream, mime_type, ext, storage_kind = storage.fetch_playback_stream(
        call.recording_url,
        range_header=request.headers.get("Range"),
    )
    status_code = getattr(upstream, "status_code", 200)
    if status_code == 416:
        if hasattr(upstream, "close"):
            upstream.close()
        return Response(b"", status=416)
    if not getattr(upstream, "ok", False):
        if hasattr(upstream, "close"):
            upstream.close()
        return None

    up_headers = getattr(upstream, "headers", {}) or {}
    resp_headers: dict[str, str] = {
        "Accept-Ranges": str(up_headers.get("Accept-Ranges") or up_headers.get("accept-ranges") or "bytes"),
        "Content-Disposition": f'inline; filename="call-{call.id}.{ext}"',
        "Cache-Control": "private, no-store, no-cache",
        "X-Recording-Storage": storage_kind,
    }
    for header_key in ("Content-Range", "Content-Length"):
        val = up_headers.get(header_key) or up_headers.get(header_key.lower())
        if val is not None:
            resp_headers[header_key] = str(val)

    def _generate():
        try:
            if hasattr(upstream, "iter_content"):
                for chunk in upstream.iter_content(chunk_size=65536):
                    if chunk:
                        yield chunk
            else:
                raw = getattr(upstream, "content", b"") or b""
                if raw:
                    yield raw
        finally:
            if hasattr(upstream, "close"):
                upstream.close()

    return Response(
        stream_with_context(_generate()),
        status=status_code,
        headers=resp_headers,
        mimetype=mime_type,
    )


@patients_bp.route("/calls/<int:call_id>/audio", methods=["GET"])
@roles_required("admin", "doctor", "nurse")
def call_audio(call_id: int):
    db = current_app.extensions["db"].get_session()
    call = db.scalars(
        select(VoiceCall).options(joinedload(VoiceCall.patient)).where(VoiceCall.id == call_id)
    ).first()
    if not call:
        abort(404)
    if not can_access_patient(g.current_user, call.patient):
        abort(403)
    resp = stream_call_recording_response(call)
    if resp is None:
        abort(404)
    return resp


@patients_bp.route("/calls/<int:call_id>/sync", methods=["POST"])
@roles_required("admin", "doctor", "nurse")
def sync_call_now(call_id: int):
    db = current_app.extensions["db"].get_session()
    call = db.scalars(
        select(VoiceCall)
        .options(joinedload(VoiceCall.patient), selectinload(VoiceCall.attempts))
        .where(VoiceCall.id == call_id)
    ).first()
    if not call:
        abort(404)
    if not can_access_patient(g.current_user, call.patient):
        abort(403)

    try:
        updated = sync_call_recording_and_transcript(
            db,
            voice_call=call,
            settings=current_app.extensions["settings"],
            heykoala_client=current_app.extensions["heykoala_client"],
            llm_router=current_app.extensions["llm_router"],
            pii_redactor=current_app.extensions["pii_redactor"],
            cloudinary_storage=current_app.extensions.get("cloudinary_storage"),
        )
        db.commit()
        invalidate_patient_cache(
            call.patient_id,
            doctor_id=call.patient.assigned_doctor_id if call.patient else None,
            nurse_id=call.patient.assigned_nurse_id if call.patient else None,
        )
        dur = next((a.duration_seconds for a in sorted(updated.attempts, key=lambda x: x.attempt_number, reverse=True) if a.duration_seconds is not None), None)
        dur_str = f"{dur}s" if dur is not None else "n/a"
        flash(
            f"Synced Call #{updated.id}: status={updated.status}, duration={dur_str}, transcript={'ready' if updated.transcript else 'not yet available'}.",
            "success",
        )
    except Exception as exc:
        db.rollback()
        flash(f"Sync failed for Call #{call_id}: {exc}", "error")
    return redirect(request.referrer or url_for("patients.calls_index"))


@patients_bp.route("/patients/<int:patient_id>/call-now", methods=["POST"])
@roles_required("admin", "doctor", "nurse")
def call_patient_now(patient_id: int):
    db = current_app.extensions["db"].get_session()
    patient = db.get(Patient, patient_id)
    if not patient:
        abort(404)
    if not can_access_patient(g.current_user, patient):
        abort(403)

    override_phone = (request.form.get("phone_number") or "").strip() or None
    purpose = (request.form.get("call_purpose") or "follow_up").strip()
    try:
        call, attempt = trigger_immediate_patient_call(
            db,
            patient=patient,
            settings=current_app.extensions["settings"],
            heykoala_client=current_app.extensions["heykoala_client"],
            llm_router=current_app.extensions["llm_router"],
            pii_redactor=current_app.extensions["pii_redactor"],
            phone_number=override_phone,
            call_purpose=purpose,
            actor_user_id=g.current_user.id,
        )
        db.commit()
        invalidate_patient_cache(
            patient.id,
            doctor_id=patient.assigned_doctor_id,
            nurse_id=patient.assigned_nurse_id,
        )
        if call.status == "in_progress":
            flash(
                f"Outbound call initiated to {call.to_number} (Call #{call.id}, Room: {call.room_name}).",
                "success",
            )
        else:
            flash(
                f"Call #{call.id} status: {call.status} ({attempt.error_message or 'retry scheduled'}).",
                "error",
            )
    except Exception as exc:
        db.rollback()
        flash(f"Failed to trigger call: {exc}", "error")
    return redirect(request.referrer or url_for("patients.patient_detail", patient_id=patient.id))
