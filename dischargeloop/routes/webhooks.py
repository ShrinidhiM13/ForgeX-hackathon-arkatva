"""HeyKoala Voice API runtime config webhook, voice tools, and call event webhooks."""

from __future__ import annotations

import json
from typing import Any

import requests
from flask import Blueprint, current_app, jsonify, request
from sqlalchemy import select

from dischargeloop.models import Appointment, CallAttempt, Caregiver, CarePlanTask, Patient, VoiceCall, utcnow
from dischargeloop.services.appointment_service import find_available_slots
from dischargeloop.services.cache_service import invalidate_patient_cache, invalidate_slots_cache
from dischargeloop.services.cloudinary_service import is_cloudinary_recording_url
from dischargeloop.services.discharge_service import get_patient_sos_context
from dischargeloop.services.escalation_service import create_escalation
from dischargeloop.services.heykoala_service import (
    build_english_call_script,
    build_runtime_agent_config,
    generalize_followup_category,
)
from dischargeloop.services.mcp_tools import (
    tool_book_appointment,
    tool_check_available_slots,
    tool_reschedule_appointment,
)
from dischargeloop.services.scheduler_service import (
    append_call_event_log,
    archive_call_recording_safely,
    process_call_outcome,
)
from dischargeloop.services.timeline_service import log_timeline_event
from dischargeloop.timezone import format_ist

webhooks_bp = Blueprint("webhooks", __name__, url_prefix="/webhooks/heykoala")


def _normalize_digits(phone: str | None) -> str:
    raw = (phone or "").strip()
    if not raw:
        return ""
    if raw.lower().startswith("sip:"):
        raw = raw[4:]
    if "@" in raw:
        raw = raw.split("@", 1)[0]
    return "".join(ch for ch in raw if ch.isdigit())


def _extract_caller_candidates(payload: dict[str, Any]) -> list[str]:
    """Collect candidate caller phone strings/digits across HeyKoala SIP/room/metadata fields."""
    candidates: list[str] = []
    meta = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
    for source in (payload, meta):
        for key in ("phone_number", "caller_number", "from_number", "from", "to_number", "participant_identity"):
            val = source.get(key)
            if isinstance(val, str) and val.strip():
                candidates.append(val.strip())
    room_name = str(payload.get("room_name") or "").strip()
    if room_name:
        import re as _re

        for run in _re.findall(r"\+?\d{10,14}", room_name):
            candidates.append(run)
    return candidates


def _is_explicit_inbound_request(payload: dict[str, Any]) -> bool:
    meta = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
    if str(payload.get("direction") or meta.get("direction") or "").lower() == "inbound":
        return True
    room_name = str(payload.get("room_name") or "").lower()
    return "inbound" in room_name or room_name.startswith("inb-")


def _find_patient_by_caller_phone(db, candidates: str | list[str] | None) -> tuple[Patient | None, str]:
    raw_list = [candidates] if isinstance(candidates, str) else list(candidates or [])
    parsed = [(c, _normalize_digits(c)) for c in raw_list if c]
    valid = [(c, d) for c, d in parsed if len(d) >= 7]
    if not valid:
        return None, "patient"

    patients = list(
        db.scalars(
            select(Patient)
            .where(Patient.status.notin_(["discharged", "cured", "completed"]))
            .order_by(Patient.id.desc())
        ).all()
    )
    caregivers = list(db.scalars(select(Caregiver).order_by(Caregiver.id.desc())).all())

    for _, digits in valid:
        tail = digits[-10:]
        for p in patients:
            p_digits = _normalize_digits(p.phone)
            if p_digits == digits or (len(p_digits) >= 10 and p_digits[-10:] == tail):
                return p, "patient"
        for cg in caregivers:
            c_digits = _normalize_digits(cg.phone)
            if c_digits == digits or (len(c_digits) >= 10 and c_digits[-10:] == tail):
                p = db.get(Patient, cg.patient_id)
                if p and (p.status or "").lower() not in {"discharged", "cured", "completed"}:
                    return p, "caregiver"
    return None, "patient"


def _build_generalized_patient_schedule(db, patient_id: int) -> list[str]:
    items: list[str] = []
    tasks = list(
        db.scalars(
            select(CarePlanTask)
            .where(
                CarePlanTask.patient_id == patient_id,
                CarePlanTask.approval_status == "approved",
                CarePlanTask.status.in_(["upcoming", "scheduled", "confirmed"]),
            )
            .order_by(CarePlanTask.due_at.asc())
            .limit(6)
        ).all()
    )
    for t in tasks:
        cat = generalize_followup_category(task_type=t.task_type, title=t.title)
        items.append(f"{cat}: {format_ist(t.due_at)} [{t.status}]")
    appts = list(
        db.scalars(
            select(Appointment)
            .where(Appointment.patient_id == patient_id, Appointment.status.in_(["pending", "confirmed", "rescheduled"]))
            .order_by(Appointment.scheduled_start.asc())
            .limit(4)
        ).all()
    )
    for a in appts:
        cat = generalize_followup_category(appointment_type=a.appointment_type)
        items.append(f"Booked {cat}: {format_ist(a.scheduled_start)} at {a.location or 'Hospital Clinic'} (Code {a.confirmation_code})")
    return items


def _resolve_voice_call(db, payload: dict[str, Any]) -> VoiceCall | None:
    call_id = request.args.get("voice_call_id", type=int)
    if not call_id and isinstance(payload.get("metadata"), dict):
        raw = payload["metadata"].get("voice_call_id")
        if raw is not None:
            call_id = int(raw)
    if call_id:
        call = db.get(VoiceCall, call_id)
        if call:
            return call

    room_name = (payload.get("room_name") or "").strip()
    if room_name:
        call = db.scalars(select(VoiceCall).where(VoiceCall.room_name == room_name)).first()
        if call:
            return call

    # Never hijack a future 'scheduled' outbound reminder when an inbound SIP call arrives
    if _is_explicit_inbound_request(payload):
        return None

    for cand in _extract_caller_candidates(payload):
        c_digits = _normalize_digits(cand)
        if len(c_digits) < 7:
            continue
        tail = c_digits[-10:]
        active_outbound = list(
            db.scalars(
                select(VoiceCall)
                .where(VoiceCall.status.in_(["in_progress", "queued"]))
                .order_by(VoiceCall.id.desc())
                .limit(20)
            ).all()
        )
        for vc in active_outbound:
            if vc.room_name and room_name and vc.room_name != room_name:
                continue
            vc_digits = _normalize_digits(vc.to_number)
            if vc.to_number == cand or vc_digits == c_digits or (len(vc_digits) >= 10 and vc_digits[-10:] == tail):
                return vc
    return None


@webhooks_bp.route("/config", methods=["POST"])
def runtime_config():
    """HeyKoala LiveKit agent POSTs {room_name, phone_number, metadata} for outbound OR inbound call config."""
    payload = request.get_json(silent=True) or {}
    db = current_app.extensions["db"].get_session()
    settings = current_app.extensions["settings"]
    room_name = (payload.get("room_name") or "").strip() or None
    call = _resolve_voice_call(db, payload)
    is_inbound = False

    if not call:
        candidates = _extract_caller_candidates(payload)
        patient, rec_type = _find_patient_by_caller_phone(db, candidates)
        if not patient:
            print(
                f"HEYKOALA_CONFIG_REJECT: room={room_name} keys={sorted(payload.keys())}",
                flush=True,
            )
            return jsonify({"allow": False, "reason": "No matching active call session or registered patient"}), 200

        is_inbound = True
        now = utcnow()
        sos_list, _ = get_patient_sos_context(db, patient.id)
        inbound_script = build_english_call_script(
            patient=patient,
            recipient_type=rec_type,
            call_purpose="inbound_check_in",
            is_inbound=True,
            sos_symptoms=sos_list,
        )
        raw_phone = next((c for c in candidates if _normalize_digits(c)), patient.phone)
        if raw_phone.lower().startswith("sip:"):
            raw_phone = raw_phone[4:].split("@", 1)[0]
        call = VoiceCall(
            patient_id=patient.id,
            recipient_type=rec_type,
            to_number=(raw_phone or patient.phone).strip(),
            from_number=settings.heykoala_from_number,
            sip_trunk_id=settings.heykoala_sip_trunk_id,
            call_purpose="inbound_check_in",
            language="en",
            ai_script=inbound_script,
            scheduled_for=now,
            status="in_progress",
            attempt_count=1,
            max_retries=1,
            room_name=room_name,
        )
        db.add(call)
        db.flush()
        db.add(
            CallAttempt(
                voice_call_id=call.id,
                attempt_number=1,
                room_name=room_name,
                status="initiated",
                raw_payload={"direction": "inbound", "webhook_payload": payload},
                started_at=now,
            )
        )
        log_timeline_event(
            db,
            patient_id=patient.id,
            event_type="call_scheduled",
            title=f"Inbound patient check-in call connected (#{call.id})",
            description=f"Caller {call.to_number} verified and connected to DischargeLoop voice assistant.",
            related_entity_type="voice_call",
            related_entity_id=call.id,
        )
        db.commit()
        invalidate_patient_cache(
            patient.id,
            doctor_id=patient.assigned_doctor_id,
            nurse_id=patient.assigned_nurse_id,
        )
    else:
        if (call.patient.status or "").lower() in {"discharged", "cured", "completed"}:
            return jsonify({"allow": False, "reason": "Patient marked as cured / monitoring stopped"}), 200
        is_inbound = call.call_purpose == "inbound_check_in"
        if room_name and not call.room_name:
            call.room_name = room_name
            db.commit()

    task = db.get(CarePlanTask, call.care_plan_task_id) if call.care_plan_task_id else None
    appt = db.get(Appointment, call.appointment_id) if call.appointment_id else None
    appt_type = None if is_inbound else (
        appt.appointment_type if appt else (task.task_type if task and task.task_type in {"doctor", "lab_test", "dressing"} else None)
    )
    slots = find_available_slots(db, appointment_type=appt_type, limit=8)
    upcoming_items = _build_generalized_patient_schedule(db, call.patient_id)
    sos_symptoms, _ = get_patient_sos_context(db, call.patient_id)

    config = build_runtime_agent_config(
        settings=settings,
        voice_call=call,
        patient=call.patient,
        task=task,
        appointment=appt,
        available_slots=slots,
        is_inbound=is_inbound,
        upcoming_items=upcoming_items,
        sos_symptoms=sos_symptoms,
    )
    return jsonify(config), 200


@webhooks_bp.route("/tools/check-slots", methods=["POST"])
def voice_check_slots():
    payload = request.get_json(silent=True) or {}
    db = current_app.extensions["db"].get_session()
    appt_type = payload.get("appointment_type", "doctor")
    limit = int(payload.get("limit", 5))
    return jsonify({"slots": tool_check_available_slots(db, appointment_type=appt_type, limit=limit)}), 200


@webhooks_bp.route("/tools/book-slot", methods=["POST"])
def voice_book_slot():
    payload = request.get_json(silent=True) or {}
    db = current_app.extensions["db"].get_session()
    try:
        result = tool_book_appointment(
            db,
            patient_id=int(payload["patient_id"]),
            slot_id=int(payload["slot_id"]),
            appointment_type=payload.get("appointment_type", "doctor"),
            care_plan_task_id=payload.get("care_plan_task_id"),
            booking_source="voice",
        )
        db.commit()
        invalidate_patient_cache(int(payload["patient_id"]))
        invalidate_slots_cache()
        return jsonify({"success": True, "appointment": result}), 200
    except Exception as exc:
        db.rollback()
        return jsonify({"success": False, "error": str(exc)}), 400


@webhooks_bp.route("/tools/reschedule-slot", methods=["POST"])
def voice_reschedule_slot():
    payload = request.get_json(silent=True) or {}
    db = current_app.extensions["db"].get_session()
    try:
        result = tool_reschedule_appointment(
            db,
            appointment_id=int(payload["appointment_id"]),
            new_slot_id=int(payload["new_slot_id"]),
            booking_source="voice",
            reason=payload.get("reason", "Rescheduled during HeyKoala voice call"),
        )
        db.commit()
        invalidate_patient_cache()
        invalidate_slots_cache()
        return jsonify({"success": True, "appointment": result}), 200
    except Exception as exc:
        db.rollback()
        return jsonify({"success": False, "error": str(exc)}), 400


@webhooks_bp.route("/tools/request-help", methods=["POST"])
def voice_request_help():
    payload = request.get_json(silent=True) or {}
    db = current_app.extensions["db"].get_session()
    patient_id = int(payload.get("patient_id") or 0)
    if not patient_id:
        return jsonify({"success": False, "error": "patient_id is required"}), 400

    esc = create_escalation(
        db,
        patient_id=patient_id,
        trigger_type="patient_help_request",
        context_text=payload.get("concern", "Patient requested nurse assistance during voice call."),
        default_pending_action="Call patient directly to resolve concern.",
        priority="high",
        voice_call_id=payload.get("voice_call_id"),
        appointment_id=payload.get("appointment_id"),
        care_plan_task_id=payload.get("care_plan_task_id"),
        llm_router=current_app.extensions["llm_router"],
        pii_redactor=current_app.extensions["pii_redactor"],
    )
    db.commit()
    invalidate_patient_cache(patient_id)
    return jsonify({"success": True, "escalation_id": esc.id}), 200


def _extract_transcript(payload: dict[str, Any]) -> str:
    raw = payload.get("transcript")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    messages = raw if isinstance(raw, list) else (payload.get("messages") or payload.get("conversation") or [])
    if isinstance(messages, list):
        lines = []
        for msg in messages:
            if isinstance(msg, dict):
                raw_role = str(msg.get("role") or msg.get("speaker") or "speaker").lower()
                role = "Agent" if raw_role in {"assistant", "agent"} else "User (Patient)"
                content = msg.get("content") or msg.get("text") or ""
                if content:
                    lines.append(f"{role}: {content}")
        return "\n".join(lines).strip()
    return ""


def _fetch_transcript_text(url: str | None) -> str:
    if not url or not url.startswith("http"):
        return ""
    try:
        r = requests.get(url, timeout=8)
        if r.ok:
            return r.text.strip()[:20000]
    except Exception:
        pass
    return ""


@webhooks_bp.route("/events", methods=["POST"])
def call_events():
    """Handle HeyKoala lifecycle events, recording/transcript URLs, and AI outcome classification."""
    payload = request.get_json(silent=True) or {}
    print("HEYKOALA_EVENT:", json.dumps(payload, default=str)[:1200], flush=True)
    db = current_app.extensions["db"].get_session()
    call = _resolve_voice_call(db, payload)
    if not call:
        return jsonify({"ignored": True, "reason": "No matching VoiceCall"}), 200

    extras = payload.get("extras") if isinstance(payload.get("extras"), dict) else {}
    event_name = (payload.get("event") or payload.get("event_type") or "").lower()
    event_status = (payload.get("status") or payload.get("call_status") or "").lower()
    transcript = _extract_transcript(payload)
    explicit_outcome = payload.get("outcome")

    terminal_events = {"room_finished", "call_ended", "completed", "failed", "recording_ready"}
    has_recording_payload = bool(
        payload.get("recording_url_signed")
        or payload.get("recording_url")
        or extras.get("recording_url_signed")
        or extras.get("recording_url")
        or extras.get("fallback_recording_url")
    )
    is_terminal = (
        event_name in terminal_events
        or event_status in {"completed", "unanswered", "no_answer", "busy", "failed"}
        or bool(transcript)
        or bool(explicit_outcome)
        or has_recording_payload
    )
    if not is_terminal:
        append_call_event_log(db, voice_call=call, event_payload=payload)
        db.commit()
        invalidate_patient_cache(call.patient_id)
        return jsonify({"voice_call_id": call.id, "status": call.status, "ack": event_name or "event"}), 200

    redis_store = current_app.extensions["redis_store"]
    lock_token = redis_store.acquire_lock(f"event:{call.id}", ttl_seconds=30)
    if not lock_token:
        return jsonify({"voice_call_id": call.id, "status": call.status, "deduplicated": True}), 200

    try:
        db.refresh(call)
        recording_url = (
            payload.get("recording_url_signed")
            or payload.get("recording_url")
            or extras.get("recording_url_signed")
            or extras.get("recording_url")
            or extras.get("fallback_recording_url")
        )
        room_name = payload.get("room_name") or call.room_name

        if call.status in {"completed", "exhausted"} and call.outcome is not None:
            if not is_cloudinary_recording_url(call.recording_url):
                late_url = recording_url
                if room_name and (event_name == "room_finished" or payload.get("fetch_recording")) and not late_url:
                    try:
                        rec = current_app.extensions["heykoala_client"].get_recordings(room_name)
                        late_url = rec.get("recording_url") or late_url
                    except Exception:
                        pass
                archived_late = archive_call_recording_safely(
                    late_url,
                    voice_call=call,
                    settings=current_app.extensions["settings"],
                    cloudinary_storage=current_app.extensions.get("cloudinary_storage"),
                )
                if archived_late:
                    call.recording_url = archived_late
                    db.commit()
                    invalidate_patient_cache(
                        call.patient_id,
                        doctor_id=call.patient.assigned_doctor_id if call.patient else None,
                        nurse_id=call.patient.assigned_nurse_id if call.patient else None,
                    )
            return jsonify(
                {
                    "voice_call_id": call.id,
                    "status": call.status,
                    "outcome": call.outcome,
                    "attempt_count": call.attempt_count,
                    "deduplicated": True,
                }
            ), 200

        if not explicit_outcome and event_status in {"unanswered", "no_answer", "busy", "failed"}:
            explicit_outcome = "missed"

        transcript_url = (
            payload.get("transcript_file_signed")
            or payload.get("transcript_file")
            or extras.get("transcript_file_signed")
            or extras.get("transcript_file")
        )
        if not transcript and transcript_url:
            transcript = _fetch_transcript_text(transcript_url)

        if room_name and (event_name == "room_finished" or payload.get("fetch_recording")):
            try:
                rec = current_app.extensions["heykoala_client"].get_recordings(room_name)
                recording_url = rec.get("recording_url") or recording_url
                if not transcript:
                    transcript = _fetch_transcript_text(rec.get("transcript_url"))
            except Exception:
                pass

        duration = payload.get("call_duration_seconds") or payload.get("duration_seconds") or extras.get("call_duration_seconds")
        updated = process_call_outcome(
            db,
            voice_call=call,
            settings=current_app.extensions["settings"],
            transcript=transcript,
            explicit_outcome=explicit_outcome,
            recording_url=recording_url,
            duration_seconds=int(round(float(duration))) if duration is not None else None,
            new_slot_id=payload.get("new_slot_id"),
            llm_router=current_app.extensions["llm_router"],
            pii_redactor=current_app.extensions["pii_redactor"],
            cloudinary_storage=current_app.extensions.get("cloudinary_storage"),
            raw_payload=payload,
        )
        db.commit()
        invalidate_patient_cache(
            updated.patient_id,
            doctor_id=updated.patient.assigned_doctor_id if updated.patient else None,
            nurse_id=updated.patient.assigned_nurse_id if updated.patient else None,
        )
        return jsonify(
            {
                "voice_call_id": updated.id,
                "status": updated.status,
                "outcome": updated.outcome,
                "attempt_count": updated.attempt_count,
            }
        ), 200
    finally:
        redis_store.release_lock(f"event:{call.id}", lock_token)
