"""REST JSON APIs for DischargeLoop (patients, summaries, plans, appointments, calls, escalations, TPA, cron)."""

from __future__ import annotations

from flask import Blueprint, current_app, g, jsonify, request
from sqlalchemy import select, text
from sqlalchemy.orm import joinedload, selectinload

from dischargeloop.models import (
    Appointment,
    CarePlan,
    Escalation,
    Patient,
    TPADocument,
    VoiceCall,
    utcnow,
)
from dischargeloop.security import can_access_patient, load_current_user, login_required, roles_required
from dischargeloop.services.appointment_service import (
    book_appointment,
    cancel_appointment,
    find_available_slots,
    reschedule_appointment,
)
from dischargeloop.services.cache_service import invalidate_patient_cache, invalidate_slots_cache
from dischargeloop.services.discharge_service import approve_care_plan, create_discharge_and_generate_plan
from dischargeloop.services.escalation_service import update_escalation
from dischargeloop.services.scheduler_service import (
    dispatch_single_call,
    process_call_outcome,
    run_scheduler_tick,
    sync_call_recording_and_transcript,
    trigger_immediate_patient_call,
)
from dischargeloop.services.timeline_service import get_patient_timeline, log_timeline_event
from dischargeloop.timezone import ist_input_to_utc

api_bp = Blueprint("api", __name__, url_prefix="/api")


@api_bp.route("/health", methods=["GET"])
def health():
    db = current_app.extensions["db"].get_session()
    redis_store = current_app.extensions["redis_store"]
    db_ok = False
    redis_ok = False
    try:
        db.execute(text("SELECT 1"))
        db_ok = True
    except Exception:
        db_ok = False
    try:
        redis_ok = redis_store.ping()
    except Exception:
        redis_ok = False
    status_code = 200 if (db_ok and redis_ok) else 503
    return jsonify({"status": "ok" if status_code == 200 else "degraded", "db": db_ok, "redis": redis_ok}), status_code


@api_bp.route("/patients", methods=["GET", "POST"])
@login_required
def api_patients():
    db = current_app.extensions["db"].get_session()
    user = g.current_user
    if request.method == "GET":
        stmt = select(Patient).order_by(Patient.id.desc())
        patients = [p.to_dict() for p in db.scalars(stmt).all() if can_access_patient(user, p)]
        return jsonify({"patients": patients}), 200

    data = request.get_json(silent=True) or {}
    if not data.get("full_name") or not data.get("phone") or not data.get("mrn"):
        return jsonify({"error": "mrn, full_name, and phone are required"}), 400

    patient = Patient(
        mrn=data["mrn"],
        full_name=data["full_name"],
        phone=data["phone"],
        email=data.get("email"),
        primary_diagnosis=data.get("primary_diagnosis"),
        assigned_doctor_id=data.get("assigned_doctor_id") or (user.id if user.role == "doctor" else None),
        assigned_nurse_id=data.get("assigned_nurse_id") or (user.id if user.role == "nurse" else None),
    )
    db.add(patient)
    db.commit()
    invalidate_patient_cache(
        patient.id,
        doctor_id=patient.assigned_doctor_id,
        nurse_id=patient.assigned_nurse_id,
    )
    return jsonify({"patient": patient.to_dict()}), 201


@api_bp.route("/patients/<int:patient_id>/timeline", methods=["GET"])
@login_required
def api_patient_timeline(patient_id: int):
    db = current_app.extensions["db"].get_session()
    patient = db.get(Patient, patient_id)
    if not patient:
        return jsonify({"error": "Patient not found"}), 404
    if not can_access_patient(g.current_user, patient):
        return jsonify({"error": "Forbidden"}), 403
    events = get_patient_timeline(db, patient_id=patient_id)
    return jsonify(
        {
            "patient_id": patient_id,
            "events": [
                {
                    "id": e.id,
                    "event_type": e.event_type,
                    "title": e.title,
                    "description": e.description,
                    "occurred_at": e.occurred_at.isoformat(),
                    "metadata": e.metadata_json,
                }
                for e in events
            ],
        }
    ), 200


@api_bp.route("/discharge-summaries", methods=["POST"])
@roles_required("doctor", "admin")
def api_create_discharge():
    db = current_app.extensions["db"].get_session()
    data = request.get_json(silent=True) or {}
    patient_id = int(data.get("patient_id") or 0)
    patient = db.get(Patient, patient_id)
    if not patient:
        return jsonify({"error": "Patient not found"}), 404
    if not can_access_patient(g.current_user, patient):
        return jsonify({"error": "Forbidden"}), 403

    try:
        summary, plan = create_discharge_and_generate_plan(
            db,
            patient_id=patient_id,
            author_id=g.current_user.id,
            settings=current_app.extensions["settings"],
            pii_redactor=current_app.extensions["pii_redactor"],
            llm_router=current_app.extensions["llm_router"],
            source_type=data.get("source_type", "form"),
            raw_text=data.get("raw_text", ""),
            notes=data.get("notes"),
            allow_opus=bool(data.get("allow_opus", False)),
        )
        db.commit()
        invalidate_patient_cache(
            patient_id,
            doctor_id=patient.assigned_doctor_id,
            nurse_id=patient.assigned_nurse_id,
        )
        return jsonify(
            {
                "discharge_summary_id": summary.id,
                "care_plan_id": plan.id,
                "model_used": summary.model_used,
                "task_count": len(plan.tasks),
            }
        ), 201
    except Exception as exc:
        db.rollback()
        return jsonify({"error": str(exc)}), 400


@api_bp.route("/care-plans/<int:care_plan_id>/approve", methods=["POST"])
@roles_required("doctor", "nurse", "admin")
def api_approve_care_plan(care_plan_id: int):
    db = current_app.extensions["db"].get_session()
    plan = db.get(CarePlan, care_plan_id)
    if not plan:
        return jsonify({"error": "Care plan not found"}), 404
    if not can_access_patient(g.current_user, plan.patient):
        return jsonify({"error": "Forbidden"}), 403

    data = request.get_json(silent=True) or {}
    plan, calls = approve_care_plan(
        db,
        care_plan_id=care_plan_id,
        approver_id=g.current_user.id,
        settings=current_app.extensions["settings"],
        redis_store=current_app.extensions["redis_store"],
        approved_task_ids=data.get("approved_task_ids"),
    )
    db.commit()
    invalidate_patient_cache(
        plan.patient_id,
        doctor_id=plan.patient.assigned_doctor_id if plan.patient else None,
        nurse_id=plan.patient.assigned_nurse_id if plan.patient else None,
    )
    return jsonify({"care_plan_id": plan.id, "status": plan.status, "scheduled_calls": len(calls)}), 200


@api_bp.route("/appointments/slots", methods=["GET"])
@login_required
def api_available_slots():
    db = current_app.extensions["db"].get_session()
    appt_type = request.args.get("appointment_type")
    slots = find_available_slots(db, appointment_type=appt_type, limit=25)
    return jsonify({"slots": [s.to_dict() for s in slots]}), 200


@api_bp.route("/appointments", methods=["POST"])
@login_required
def api_book_appointment():
    db = current_app.extensions["db"].get_session()
    data = request.get_json(silent=True) or {}
    patient_id = int(data.get("patient_id") or 0)
    patient = db.get(Patient, patient_id)
    if not patient or not can_access_patient(g.current_user, patient):
        return jsonify({"error": "Forbidden or patient missing"}), 403

    try:
        scheduled_start = ist_input_to_utc(data["scheduled_start"]) if data.get("scheduled_start") else None
        appt = book_appointment(
            db,
            patient_id=patient_id,
            appointment_type=data.get("appointment_type", "doctor"),
            slot_id=data.get("slot_id"),
            scheduled_start=scheduled_start,
            care_plan_task_id=data.get("care_plan_task_id"),
            booking_source=data.get("booking_source", "manual"),
            actor_user_id=g.current_user.id,
        )
        db.commit()
        invalidate_slots_cache()
        invalidate_patient_cache(
            patient_id,
            doctor_id=patient.assigned_doctor_id,
            nurse_id=patient.assigned_nurse_id,
        )
        return jsonify({"appointment": appt.to_dict()}), 201
    except Exception as exc:
        db.rollback()
        return jsonify({"error": str(exc)}), 400


@api_bp.route("/appointments/<int:appointment_id>/reschedule", methods=["POST"])
@login_required
def api_reschedule_appointment(appointment_id: int):
    db = current_app.extensions["db"].get_session()
    appt = db.get(Appointment, appointment_id)
    if not appt or not can_access_patient(g.current_user, appt.patient):
        return jsonify({"error": "Not found or forbidden"}), 403
    data = request.get_json(silent=True) or {}
    try:
        new_start = ist_input_to_utc(data["new_start"]) if data.get("new_start") else None
        updated = reschedule_appointment(
            db,
            appointment_id=appointment_id,
            new_slot_id=data.get("new_slot_id"),
            new_start=new_start,
            actor_user_id=g.current_user.id,
            reason=data.get("reason"),
        )
        db.commit()
        invalidate_slots_cache()
        invalidate_patient_cache(
            appt.patient_id,
            doctor_id=appt.patient.assigned_doctor_id if appt.patient else None,
            nurse_id=appt.patient.assigned_nurse_id if appt.patient else None,
        )
        return jsonify({"appointment": updated.to_dict()}), 200
    except Exception as exc:
        db.rollback()
        return jsonify({"error": str(exc)}), 400


@api_bp.route("/appointments/<int:appointment_id>/cancel", methods=["POST"])
@login_required
def api_cancel_appointment(appointment_id: int):
    db = current_app.extensions["db"].get_session()
    appt = db.get(Appointment, appointment_id)
    if not appt or not can_access_patient(g.current_user, appt.patient):
        return jsonify({"error": "Not found or forbidden"}), 403
    updated = cancel_appointment(db, appointment_id=appointment_id, actor_user_id=g.current_user.id)
    db.commit()
    invalidate_slots_cache()
    invalidate_patient_cache(
        appt.patient_id,
        doctor_id=appt.patient.assigned_doctor_id if appt.patient else None,
        nurse_id=appt.patient.assigned_nurse_id if appt.patient else None,
    )
    return jsonify({"appointment": updated.to_dict()}), 200


@api_bp.route("/calls/<int:call_id>/dispatch", methods=["POST"])
@roles_required("admin", "doctor", "nurse")
def api_dispatch_call(call_id: int):
    db = current_app.extensions["db"].get_session()
    call = db.get(VoiceCall, call_id)
    if not call or not can_access_patient(g.current_user, call.patient):
        return jsonify({"error": "Not found or forbidden"}), 404
    attempt = dispatch_single_call(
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
    return jsonify({"call_id": call.id, "call_status": call.status, "attempt_status": attempt.status}), 200


@api_bp.route("/calls/<int:call_id>/sync", methods=["POST"])
@roles_required("admin", "doctor", "nurse")
def api_sync_call(call_id: int):
    db = current_app.extensions["db"].get_session()
    call = db.scalars(
        select(VoiceCall)
        .options(joinedload(VoiceCall.patient), selectinload(VoiceCall.attempts))
        .where(VoiceCall.id == call_id)
    ).first()
    if not call or not can_access_patient(g.current_user, call.patient):
        return jsonify({"error": "Not found or forbidden"}), 404
    updated = sync_call_recording_and_transcript(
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
    dur = next((a.duration_seconds for a in sorted(updated.attempts, key=lambda x: x.attempt_number, reverse=True) if a.duration_seconds is not None), None)
    return jsonify(
        {
            "call_id": updated.id,
            "status": updated.status,
            "outcome": updated.outcome,
            "duration_seconds": dur,
            "recording_url": updated.recording_url,
            "transcript": updated.transcript,
        }
    ), 200


@api_bp.route("/patients/<int:patient_id>/call-now", methods=["POST"])
@roles_required("admin", "doctor", "nurse")
def api_call_patient_now(patient_id: int):
    db = current_app.extensions["db"].get_session()
    patient = db.get(Patient, patient_id)
    if not patient or not can_access_patient(g.current_user, patient):
        return jsonify({"error": "Not found or forbidden"}), 404
    data = request.get_json(silent=True) or {}
    try:
        call, attempt = trigger_immediate_patient_call(
            db,
            patient=patient,
            settings=current_app.extensions["settings"],
            heykoala_client=current_app.extensions["heykoala_client"],
            llm_router=current_app.extensions["llm_router"],
            pii_redactor=current_app.extensions["pii_redactor"],
            phone_number=data.get("phone_number"),
            call_purpose=data.get("call_purpose", "follow_up"),
            actor_user_id=g.current_user.id,
        )
        db.commit()
        invalidate_patient_cache(
            patient.id,
            doctor_id=patient.assigned_doctor_id,
            nurse_id=patient.assigned_nurse_id,
        )
        return jsonify(
            {
                "voice_call_id": call.id,
                "to_number": call.to_number,
                "status": call.status,
                "room_name": call.room_name,
                "sip_call_id": call.sip_call_id,
                "attempt_status": attempt.status,
                "error_message": attempt.error_message,
            }
        ), 200 if call.status == "in_progress" else 502
    except Exception as exc:
        db.rollback()
        return jsonify({"error": str(exc)}), 400


@api_bp.route("/calls/<int:call_id>/outcome", methods=["POST"])
@roles_required("admin", "doctor", "nurse")
def api_call_outcome(call_id: int):
    db = current_app.extensions["db"].get_session()
    call = db.get(VoiceCall, call_id)
    if not call or not can_access_patient(g.current_user, call.patient):
        return jsonify({"error": "Not found or forbidden"}), 404
    data = request.get_json(silent=True) or {}
    updated = process_call_outcome(
        db,
        voice_call=call,
        settings=current_app.extensions["settings"],
        transcript=data.get("transcript", ""),
        explicit_outcome=data.get("outcome"),
        new_slot_id=data.get("new_slot_id"),
        llm_router=current_app.extensions["llm_router"],
        pii_redactor=current_app.extensions["pii_redactor"],
    )
    db.commit()
    invalidate_patient_cache(
        call.patient_id,
        doctor_id=call.patient.assigned_doctor_id if call.patient else None,
        nurse_id=call.patient.assigned_nurse_id if call.patient else None,
    )
    return jsonify({"call_id": updated.id, "status": updated.status, "outcome": updated.outcome}), 200


@api_bp.route("/escalations", methods=["GET"])
@login_required
def api_list_escalations():
    db = current_app.extensions["db"].get_session()
    items = [
        {
            "id": e.id,
            "patient_id": e.patient_id,
            "trigger_type": e.trigger_type,
            "priority": e.priority,
            "ai_summary": e.ai_summary,
            "pending_action": e.pending_action,
            "status": e.status,
            "assigned_nurse_id": e.assigned_nurse_id,
        }
        for e in db.scalars(
            select(Escalation).options(joinedload(Escalation.patient)).order_by(Escalation.created_at.desc())
        ).all()
        if can_access_patient(g.current_user, e.patient)
    ]
    return jsonify({"escalations": items}), 200


@api_bp.route("/escalations/<int:escalation_id>", methods=["PATCH", "POST"])
@roles_required("nurse", "admin")
def api_update_escalation(escalation_id: int):
    db = current_app.extensions["db"].get_session()
    esc = db.get(Escalation, escalation_id)
    if not esc or not can_access_patient(g.current_user, esc.patient):
        return jsonify({"error": "Not found or forbidden"}), 404
    data = request.get_json(silent=True) or {}
    updated = update_escalation(
        db,
        escalation_id=escalation_id,
        status=data.get("status"),
        assigned_nurse_id=data.get("assigned_nurse_id"),
        resolution_notes=data.get("resolution_notes"),
        actor_user_id=g.current_user.id,
    )
    db.commit()
    invalidate_patient_cache(
        esc.patient_id,
        doctor_id=esc.patient.assigned_doctor_id if esc.patient else None,
        nurse_id=esc.patient.assigned_nurse_id if esc.patient else None,
    )
    return jsonify({"id": updated.id, "status": updated.status}), 200


@api_bp.route("/tpa-documents", methods=["GET", "POST"])
@login_required
def api_tpa_documents():
    db = current_app.extensions["db"].get_session()
    if request.method == "GET":
        docs = [
            {
                "id": d.id,
                "patient_id": d.patient_id,
                "document_name": d.document_name,
                "document_type": d.document_type,
                "status": d.status,
            }
            for d in db.scalars(
                select(TPADocument).options(joinedload(TPADocument.patient)).order_by(TPADocument.created_at.desc())
            ).all()
            if can_access_patient(g.current_user, d.patient)
        ]
        return jsonify({"tpa_documents": docs}), 200

    data = request.get_json(silent=True) or {}
    patient_id = int(data.get("patient_id") or 0)
    patient = db.get(Patient, patient_id)
    if not patient or not can_access_patient(g.current_user, patient):
        return jsonify({"error": "Forbidden or patient missing"}), 403
    status = data.get("status", "pending")
    if status not in {"pending", "submitted", "completed"}:
        return jsonify({"error": "Invalid TPA status"}), 400

    now = utcnow()
    doc = TPADocument(
        patient_id=patient_id,
        document_name=data.get("document_name", "TPA Document"),
        document_type=data.get("document_type", "Claim Form"),
        tpa_provider=data.get("tpa_provider"),
        claim_reference=data.get("claim_reference"),
        status=status,
        submitted_at=now if status in {"submitted", "completed"} else None,
        completed_at=now if status == "completed" else None,
        uploaded_by=g.current_user.id,
    )
    db.add(doc)
    log_timeline_event(
        db,
        patient_id=patient_id,
        event_type="tpa_updated",
        title=f"TPA document added: {doc.document_name} ({doc.status})",
        related_entity_type="tpa_document",
        actor_user_id=g.current_user.id,
    )
    db.commit()
    invalidate_patient_cache(
        patient_id,
        doctor_id=patient.assigned_doctor_id,
        nurse_id=patient.assigned_nurse_id,
    )
    return jsonify({"id": doc.id, "status": doc.status}), 201


@api_bp.route("/cron/scheduler-tick", methods=["POST"])
def api_cron_scheduler_tick():
    """Stateless cron endpoint for Vercel Cron or external worker ticks."""
    settings = current_app.extensions["settings"]
    auth_header = request.headers.get("Authorization", "")
    user = load_current_user()
    authorized_by_secret = auth_header == f"Bearer {settings.secret_key}"
    authorized_by_admin = user is not None and user.role == "admin"
    if not (authorized_by_secret or authorized_by_admin):
        return jsonify({"error": "Unauthorized"}), 401
    summary = run_scheduler_tick(current_app)
    invalidate_patient_cache()
    return jsonify(summary), 200


@api_bp.route("/mcp/tools", methods=["GET"])
@login_required
def api_list_mcp_tools():
    mcp_server = current_app.extensions["mcp_server"]
    tools = list(mcp_server._tool_manager._tools.keys()) if hasattr(mcp_server, "_tool_manager") else []
    return jsonify({"server": "DischargeLoop-MCP", "tools": tools}), 200
