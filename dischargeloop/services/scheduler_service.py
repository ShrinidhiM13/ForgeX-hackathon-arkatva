"""Smart call scheduling, Redis job queue dispatch, retries, and APScheduler lifecycle."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from flask import current_app, has_app_context
from sqlalchemy import select
from sqlalchemy.orm import Session

if TYPE_CHECKING:
    from apscheduler.schedulers.background import BackgroundScheduler

from dischargeloop.config import Settings
from dischargeloop.models import (
    Appointment,
    CallAttempt,
    Caregiver,
    CarePlan,
    CarePlanTask,
    Patient,
    SystemSetting,
    VoiceCall,
    utcnow,
)
from dischargeloop.services.appointment_service import find_available_slots, reschedule_appointment
from dischargeloop.services.cloudinary_service import CloudinaryAudioStorage, is_cloudinary_recording_url
from dischargeloop.services.escalation_service import create_escalation
from dischargeloop.services.heykoala_service import (
    HeyKoalaClient,
    build_english_call_script,
    format_call_transcript,
)
from dischargeloop.services.llm_router import LLMRouter
from dischargeloop.services.pii_redactor import PIIRedactor
from dischargeloop.services.redis_store import RedisStore
from dischargeloop.services.timeline_service import log_timeline_event
from dischargeloop.timezone import format_ist, now_ist, to_ist

logger = logging.getLogger(__name__)

CALL_PURPOSE_BY_TASK_TYPE = {
    "appointment": "appointment_reminder",
    "lab_test": "lab_reminder",
    "dressing": "dressing_reminder",
    "follow_up": "follow_up",
    "medication": "follow_up",
}

_STOPPED_PATIENT_STATUSES = {"cured", "discharged", "completed"}


def _infer_call_purpose(task: CarePlanTask) -> str:
    title_low = (task.title or "").lower()
    if task.task_type == "follow_up" and any(k in title_low for k in ("sos", "symptom", "periodic recovery")):
        return "sos_check_in"
    return CALL_PURPOSE_BY_TASK_TYPE.get(task.task_type, "follow_up")


def get_retry_policy(session: Session, settings: Settings) -> tuple[int, int]:
    """Read configurable max_retries and retry_interval_minutes from DB settings or defaults."""
    rows = {
        r.setting_key: r.setting_value
        for r in session.scalars(
            select(SystemSetting).where(
                SystemSetting.setting_key.in_(["max_call_retries", "retry_interval_minutes"])
            )
        ).all()
    }
    max_retries = int(rows["max_call_retries"]) if "max_call_retries" in rows else settings.max_call_retries
    interval_mins = int(rows["retry_interval_minutes"]) if "retry_interval_minutes" in rows else settings.retry_interval_minutes
    return max_retries, interval_mins


def _resolve_call_recipient(session: Session, patient: Patient) -> tuple[str, str, int | None]:
    caregiver = session.scalars(
        select(Caregiver)
        .where(Caregiver.patient_id == patient.id)
        .order_by(Caregiver.preferred_for_calls.desc(), Caregiver.is_primary.desc())
    ).first()
    if caregiver and (caregiver.preferred_for_calls or not patient.phone):
        return "caregiver", caregiver.phone, caregiver.id
    return "patient", patient.phone, None


def schedule_calls_for_care_plan(
    session: Session,
    *,
    care_plan_id: int,
    settings: Settings,
    redis_store: RedisStore | None = None,
    actor_user_id: int | None = None,
) -> list[VoiceCall]:
    """Schedule deduplicated English outbound calls for approved tasks in a care plan."""
    plan = session.get(CarePlan, care_plan_id)
    if not plan or plan.status not in {"approved", "active"}:
        return []

    patient = session.get(Patient, plan.patient_id)
    if not patient or (patient.status or "").lower() in _STOPPED_PATIENT_STATUSES:
        return []

    from dischargeloop.services.discharge_service import get_patient_sos_context

    sos_symptoms, _ = get_patient_sos_context(session, patient.id)
    max_retries, _ = get_retry_policy(session, settings)
    now = utcnow()
    created_calls: list[VoiceCall] = []

    tasks = list(
        session.scalars(
            select(CarePlanTask).where(
                CarePlanTask.care_plan_id == care_plan_id,
                CarePlanTask.approval_status == "approved",
                CarePlanTask.requires_call.is_(True),
                CarePlanTask.status.in_(["upcoming", "scheduled"]),
            )
        ).all()
    )

    for task in tasks:
        scheduled_for = task.due_at - timedelta(hours=task.reminder_hours_before)
        if scheduled_for < now:
            scheduled_for = now

        dedupe_key = f"task:{task.id}:{to_ist(scheduled_for).date().isoformat()}"
        if redis_store and not redis_store.set_if_absent(f"app:dedupe:call:{dedupe_key}", "1", ttl_seconds=86400 * 7):
            # Also verify DB in case Redis key persisted across reset; DB unique key is authoritative
            if session.scalars(select(VoiceCall).where(VoiceCall.dedupe_key == dedupe_key)).first():
                continue

        if session.scalars(select(VoiceCall).where(VoiceCall.dedupe_key == dedupe_key)).first():
            continue

        recipient_type, to_number, caregiver_id = _resolve_call_recipient(session, patient)
        linked_appt = session.scalars(
            select(Appointment).where(
                Appointment.care_plan_task_id == task.id,
                Appointment.status != "cancelled",
            )
        ).first()
        purpose = _infer_call_purpose(task)
        script = build_english_call_script(
            patient=patient,
            recipient_type=recipient_type,
            call_purpose=purpose,
            task=task,
            appointment=linked_appt,
            sos_symptoms=sos_symptoms,
        )

        call = VoiceCall(
            patient_id=patient.id,
            caregiver_id=caregiver_id,
            care_plan_task_id=task.id,
            appointment_id=linked_appt.id if linked_appt else None,
            dedupe_key=dedupe_key,
            recipient_type=recipient_type,
            to_number=to_number,
            from_number=settings.heykoala_from_number,
            sip_trunk_id=settings.heykoala_sip_trunk_id,
            call_purpose=purpose,
            language="en",
            ai_script=script,
            scheduled_for=scheduled_for,
            status="scheduled",
            max_retries=max_retries,
        )
        session.add(call)
        session.flush()
        task.status = "scheduled"

        log_timeline_event(
            session,
            patient_id=patient.id,
            event_type="call_scheduled",
            title=f"Voice reminder scheduled ({purpose.replace('_', ' ')})",
            description=f"Outbound English call to {recipient_type} scheduled for {format_ist(scheduled_for)}.",
            related_entity_type="voice_call",
            related_entity_id=call.id,
            actor_user_id=actor_user_id,
        )
        created_calls.append(call)

    return created_calls


def enqueue_due_calls(
    session: Session,
    *,
    redis_store: RedisStore,
    now: datetime | None = None,
) -> int:
    """Move due scheduled/retry calls into app:queue:voice_calls under distributed lock."""
    ref_time = now or utcnow()
    lock_token = redis_store.acquire_lock("enqueue_due_calls", ttl_seconds=25)
    if not lock_token:
        return 0

    enqueued = 0
    try:
        due_scheduled = list(
            session.scalars(
                select(VoiceCall).where(
                    VoiceCall.status == "scheduled",
                    VoiceCall.scheduled_for <= ref_time,
                )
            ).all()
        )
        due_retries = list(
            session.scalars(
                select(VoiceCall).where(
                    VoiceCall.status == "retry_scheduled",
                    VoiceCall.next_retry_at <= ref_time,
                )
            ).all()
        )
        for call in due_scheduled + due_retries:
            p = session.get(Patient, call.patient_id)
            if p and (p.status or "").lower() in _STOPPED_PATIENT_STATUSES:
                call.status = "cancelled"
                call.outcome = "cancelled"
                call.outcome_summary = "Skipped: patient marked as cured / done."
                call.next_retry_at = None
                continue
            call.status = "queued"
            redis_store.enqueue_job(
                "app:queue:voice_calls",
                {"voice_call_id": call.id, "enqueued_at": ref_time.isoformat()},
            )
            enqueued += 1
        session.flush()
    finally:
        redis_store.release_lock("enqueue_due_calls", lock_token)
    return enqueued


def _is_local_url(url: str | None) -> bool:
    u = (url or "").strip().lower()
    return u.startswith(("http://localhost", "http://127.0.0.1"))


def _resolve_dispatch_webhook_url(settings: Settings, voice_call_id: int) -> str:
    webhook_url = settings.heykoala_webhook_url
    if _is_local_url(webhook_url) and has_app_context():
        try:
            from flask import has_request_context, request

            if has_request_context():
                req_root = request.url_root.rstrip("/")
                if not _is_local_url(req_root):
                    webhook_url = f"{req_root}/webhooks/heykoala/config"
        except Exception:
            pass
    if "?" not in webhook_url:
        webhook_url = f"{webhook_url}?voice_call_id={voice_call_id}"
    return webhook_url


def dispatch_single_call(
    session: Session,
    *,
    voice_call: VoiceCall,
    settings: Settings,
    heykoala_client: HeyKoalaClient,
    llm_router: LLMRouter | None = None,
    pii_redactor: PIIRedactor | None = None,
) -> CallAttempt:
    """Execute one outbound call attempt via HeyKoala and handle immediate API failure."""
    voice_call.attempt_count += 1
    attempt = CallAttempt(
        voice_call_id=voice_call.id,
        attempt_number=voice_call.attempt_count,
        status="initiated",
        started_at=utcnow(),
    )
    session.add(attempt)
    session.commit()

    try:
        webhook_url = _resolve_dispatch_webhook_url(settings, voice_call.id)
        result_payload = heykoala_client.make_phone_call(
            to_numbers=[voice_call.to_number],
            webhook_url=webhook_url,
            from_number=voice_call.from_number or settings.heykoala_from_number,
            sip_trunk_id=voice_call.sip_trunk_id or settings.heykoala_sip_trunk_id,
        )
        first = (result_payload.get("results") or [{}])[0]
        if first.get("success", False):
            attempt.room_name = first.get("room_name") or f"dl-call-{voice_call.id}-{uuid.uuid4().hex[:6]}"
            attempt.sip_call_id = first.get("sip_call_id")
            attempt.dispatch_id = first.get("dispatch_id")
            attempt.raw_payload = result_payload
            voice_call.room_name = attempt.room_name
            voice_call.sip_call_id = attempt.sip_call_id
            voice_call.status = "in_progress"
            return attempt

        err_msg = first.get("error") or first.get("message") or "HeyKoala call dispatch failed"
        attempt.status = "failed"
        attempt.error_message = err_msg
        attempt.raw_payload = result_payload
        attempt.ended_at = utcnow()
        handle_failed_attempt(
            session,
            voice_call=voice_call,
            settings=settings,
            reason=err_msg,
            llm_router=llm_router,
            pii_redactor=pii_redactor,
        )
        return attempt
    except Exception as exc:
        attempt.status = "failed"
        attempt.error_message = str(exc)
        attempt.ended_at = utcnow()
        handle_failed_attempt(
            session,
            voice_call=voice_call,
            settings=settings,
            reason=str(exc),
            llm_router=llm_router,
            pii_redactor=pii_redactor,
        )
        return attempt


def handle_failed_attempt(
    session: Session,
    *,
    voice_call: VoiceCall,
    settings: Settings,
    reason: str,
    llm_router: LLMRouter | None = None,
    pii_redactor: PIIRedactor | None = None,
) -> None:
    """Retry unanswered/failed calls within limits, or exhaust and escalate to a nurse."""
    max_retries, retry_interval_mins = get_retry_policy(session, settings)
    effective_max = voice_call.max_retries or max_retries
    now = utcnow()

    if voice_call.attempt_count < effective_max:
        voice_call.status = "retry_scheduled"
        voice_call.outcome = "missed"
        voice_call.next_retry_at = now + timedelta(minutes=retry_interval_mins)
        log_timeline_event(
            session,
            patient_id=voice_call.patient_id,
            event_type="call_failed",
            title=f"Call attempt #{voice_call.attempt_count} unsuccessful; retry scheduled",
            description=f"{reason}. Next retry at {format_ist(voice_call.next_retry_at)}.",
            related_entity_type="voice_call",
            related_entity_id=voice_call.id,
        )
        return

    voice_call.status = "exhausted"
    voice_call.outcome = "missed"
    voice_call.completed_at = now
    if voice_call.care_plan_task_id:
        task = session.get(CarePlanTask, voice_call.care_plan_task_id)
        if task and task.status in {"upcoming", "scheduled"} and task.due_at <= now:
            task.status = "missed"
            log_timeline_event(
                session,
                patient_id=voice_call.patient_id,
                event_type="task_missed",
                title=f"Missed care task: {task.title}",
                description="Marked missed after repeated unanswered reminder calls.",
                related_entity_type="care_plan_task",
                related_entity_id=task.id,
            )

    log_timeline_event(
        session,
        patient_id=voice_call.patient_id,
        event_type="call_failed",
        title=f"Repeated call failures ({voice_call.attempt_count} attempts exhausted)",
        description=reason,
        related_entity_type="voice_call",
        related_entity_id=voice_call.id,
    )
    create_escalation(
        session,
        patient_id=voice_call.patient_id,
        trigger_type="repeated_failed_calls",
        context_text=(
            f"Patient unreachable after {voice_call.attempt_count} automated English voice call attempts "
            f"for {voice_call.call_purpose}. Last reason: {reason}"
        ),
        default_pending_action="Contact patient or primary caregiver manually to confirm follow-up.",
        priority="high",
        voice_call_id=voice_call.id,
        appointment_id=voice_call.appointment_id,
        care_plan_task_id=voice_call.care_plan_task_id,
        llm_router=llm_router,
        pii_redactor=pii_redactor,
    )


def process_call_queue(
    session: Session,
    *,
    redis_store: RedisStore,
    settings: Settings,
    heykoala_client: HeyKoalaClient,
    llm_router: LLMRouter | None = None,
    pii_redactor: PIIRedactor | None = None,
    max_jobs: int = 20,
) -> int:
    """Drain up to max_jobs from app:queue:voice_calls safely using per-call locks."""
    processed = 0
    for _ in range(max_jobs):
        job = redis_store.dequeue_job("app:queue:voice_calls")
        if not job:
            break
        call_id = int(job["voice_call_id"])
        lock_token = redis_store.acquire_lock(f"call:{call_id}", ttl_seconds=60)
        if not lock_token:
            continue
        try:
            call = session.get(VoiceCall, call_id)
            if not call or call.status not in {"queued", "scheduled", "retry_scheduled"}:
                continue
            p = session.get(Patient, call.patient_id)
            if p and (p.status or "").lower() in _STOPPED_PATIENT_STATUSES:
                call.status = "cancelled"
                call.outcome = "cancelled"
                call.outcome_summary = "Stopped before dial: patient marked as cured / done."
                call.next_retry_at = None
                continue
            dispatch_single_call(
                session,
                voice_call=call,
                settings=settings,
                heykoala_client=heykoala_client,
                llm_router=llm_router,
                pii_redactor=pii_redactor,
            )
            processed += 1
        finally:
            redis_store.release_lock(f"call:{call_id}", lock_token)
    session.flush()
    return processed


def _resolve_cloudinary_storage(
    settings: Settings,
    cloudinary_storage: CloudinaryAudioStorage | None = None,
) -> CloudinaryAudioStorage:
    if cloudinary_storage is not None:
        return cloudinary_storage
    if has_app_context() and "cloudinary_storage" in current_app.extensions:
        return current_app.extensions["cloudinary_storage"]
    return CloudinaryAudioStorage(settings=settings)


def archive_call_recording_safely(
    source_url: str | None,
    *,
    voice_call: VoiceCall,
    settings: Settings,
    cloudinary_storage: CloudinaryAudioStorage | None = None,
) -> str | None:
    """Upload a remote call recording privately to Cloudinary, failing soft on transient errors."""
    if not source_url:
        return None
    storage = _resolve_cloudinary_storage(settings, cloudinary_storage)
    if not storage.is_configured or is_cloudinary_recording_url(source_url):
        return source_url
    try:
        archived = storage.archive_remote_audio(
            source_url,
            voice_call_id=voice_call.id,
            room_name=voice_call.room_name,
        )
        return archived or source_url
    except ValueError as exc:
        logger.warning("Skipped invalid source audio for VoiceCall #%s: %s", voice_call.id, exc)
        if voice_call.recording_url and is_cloudinary_recording_url(voice_call.recording_url):
            return voice_call.recording_url
        return None
    except Exception as exc:
        logger.warning("Cloudinary archival failed for VoiceCall #%s: %s", voice_call.id, exc)
        if voice_call.recording_url and is_cloudinary_recording_url(voice_call.recording_url):
            return voice_call.recording_url
        return source_url


def process_call_outcome(
    session: Session,
    *,
    voice_call: VoiceCall,
    settings: Settings,
    transcript: str = "",
    explicit_outcome: str | None = None,
    recording_url: str | None = None,
    duration_seconds: int | None = None,
    new_slot_id: int | None = None,
    llm_router: LLMRouter | None = None,
    pii_redactor: PIIRedactor | None = None,
    cloudinary_storage: CloudinaryAudioStorage | None = None,
    raw_payload: dict[str, Any] | None = None,
) -> VoiceCall:
    """Classify voice call outcome, update appointments/tasks, and trigger retries or escalations."""
    patient = session.get(Patient, voice_call.patient_id)
    if not patient:
        raise ValueError(f"Patient {voice_call.patient_id} not found.")

    outcome = explicit_outcome
    concern_summary = ""
    preferred_hint = ""
    reported_symptoms = False
    sos_alert = False
    symptom_notes = ""

    from dischargeloop.services.workflows import build_call_outcome_graph, detect_user_reported_symptoms

    if not outcome and llm_router is not None and pii_redactor is not None:
        graph = build_call_outcome_graph(pii_redactor, llm_router)
        res = graph.invoke(
            {
                "transcript": transcript,
                "call_purpose": voice_call.call_purpose,
                "known_entities": {"name": patient.full_name, "phone": patient.phone, "mrn": patient.mrn},
            }
        )
        outcome = res.get("outcome", "unknown")
        concern_summary = res.get("concern_summary", "")
        preferred_hint = res.get("preferred_time_hint", "")
        reported_symptoms = bool(res.get("reported_worsening_symptoms", False))
        sos_alert = bool(res.get("sos_alert_triggered", False))
        symptom_notes = str(res.get("symptom_notes") or "").strip()
    elif not outcome:
        outcome = "missed" if not transcript.strip() else "unknown"

    if transcript.strip():
        det_reported, det_sos, det_notes = detect_user_reported_symptoms(transcript)
        if det_reported:
            reported_symptoms = True
            sos_alert = sos_alert or det_sos
            if not symptom_notes:
                symptom_notes = det_notes

    formatted_transcript = format_call_transcript(transcript) if transcript else ""
    if formatted_transcript:
        voice_call.transcript = formatted_transcript
    if recording_url:
        archived_url = archive_call_recording_safely(
            recording_url,
            voice_call=voice_call,
            settings=settings,
            cloudinary_storage=cloudinary_storage,
        )
        if archived_url:
            voice_call.recording_url = archived_url
    voice_call.outcome = outcome
    voice_call.outcome_summary = concern_summary or f"Detected outcome: {outcome}"

    latest_attempt = session.scalars(
        select(CallAttempt)
        .where(CallAttempt.voice_call_id == voice_call.id)
        .order_by(CallAttempt.attempt_number.desc())
    ).first()
    if latest_attempt:
        latest_attempt.status = "unanswered" if outcome == "missed" else "completed"
        latest_attempt.outcome = outcome
        latest_attempt.transcript = formatted_transcript or latest_attempt.transcript
        latest_attempt.duration_seconds = duration_seconds or latest_attempt.duration_seconds
        if raw_payload:
            existing = dict(latest_attempt.raw_payload or {})
            events = list(existing.get("events") or [])
            events.append({"received_at_ist": format_ist(now_ist()), "payload": raw_payload})
            existing["events"] = events[-25:]
            existing["last_event"] = raw_payload
            latest_attempt.raw_payload = existing
        latest_attempt.ended_at = utcnow()

    if outcome == "missed":
        if voice_call.call_purpose == "inbound_check_in":
            voice_call.status = "completed"
            voice_call.outcome_summary = "Inbound caller disconnected before conversation."
            voice_call.completed_at = utcnow()
            return voice_call
        handle_failed_attempt(
            session,
            voice_call=voice_call,
            settings=settings,
            reason="Call unanswered / missed by recipient",
            llm_router=llm_router,
            pii_redactor=pii_redactor,
        )
        return voice_call

    voice_call.status = "completed"
    voice_call.completed_at = utcnow()

    appt = session.get(Appointment, voice_call.appointment_id) if voice_call.appointment_id else None
    task = session.get(CarePlanTask, voice_call.care_plan_task_id) if voice_call.care_plan_task_id else None

    if outcome == "confirmed":
        if appt:
            appt.status = "confirmed"
        if task:
            task.status = "confirmed"
        log_timeline_event(
            session,
            patient_id=patient.id,
            event_type="call_completed",
            title=f"Call completed: Patient confirmed ({voice_call.call_purpose.replace('_', ' ')})",
            description=voice_call.outcome_summary,
            related_entity_type="voice_call",
            related_entity_id=voice_call.id,
        )
    elif outcome == "requested_reschedule":
        chosen_slot_id = new_slot_id
        if appt and chosen_slot_id is None:
            open_slots = find_available_slots(
                session,
                appointment_type=appt.appointment_type,
                after_dt=appt.scheduled_start + timedelta(hours=1),
                limit=1,
            )
            if open_slots:
                chosen_slot_id = open_slots[0].id
        if appt and chosen_slot_id is not None:
            reschedule_appointment(
                session,
                appointment_id=appt.id,
                new_slot_id=chosen_slot_id,
                booking_source="voice",
                reason=preferred_hint or "Rescheduled during voice call",
            )
        else:
            create_escalation(
                session,
                patient_id=patient.id,
                trigger_type="missed_appointment",
                context_text=f"Patient requested reschedule ({preferred_hint or 'no slot matched'}). {concern_summary}",
                default_pending_action="Offer and confirm an alternate appointment slot manually.",
                priority="medium",
                voice_call_id=voice_call.id,
                appointment_id=appt.id if appt else None,
                care_plan_task_id=task.id if task else None,
                llm_router=llm_router,
                pii_redactor=pii_redactor,
            )
    elif outcome == "rejected":
        if appt:
            appt.status = "cancelled"
        if task:
            task.status = "missed"
        create_escalation(
            session,
            patient_id=patient.id,
            trigger_type="rejected_appointment",
            context_text=f"Patient rejected scheduled appointment/task during voice call. {concern_summary}",
            default_pending_action="Follow up with patient to understand reason for rejection and re-engage.",
            priority="high",
            voice_call_id=voice_call.id,
            appointment_id=appt.id if appt else None,
            care_plan_task_id=task.id if task else None,
            llm_router=llm_router,
            pii_redactor=pii_redactor,
        )
    elif outcome in {"requested_help", "needs_human_assistance"}:
        escalate_trigger = (
            "patient_help_request"
            if outcome == "requested_help"
            else ("sos_symptom_alert" if (sos_alert or reported_symptoms) else "needs_human_assistance")
        )
        esc_priority = "critical" if (outcome == "needs_human_assistance" or sos_alert) else "high"
        esc_context = (
            f"Patient reported worsening/SOS symptoms during call: {symptom_notes or concern_summary or transcript[:500]}"
            if (reported_symptoms or sos_alert)
            else f"Patient requested human/nurse help during call. {concern_summary or transcript[:500]}"
        )
        create_escalation(
            session,
            patient_id=patient.id,
            trigger_type=escalate_trigger,
            context_text=esc_context,
            default_pending_action=(
                "Call patient urgently to triage reported worsening or SOS symptoms."
                if (reported_symptoms or sos_alert)
                else "Call patient promptly to address clinical or logistical questions."
            ),
            priority=esc_priority,
            voice_call_id=voice_call.id,
            appointment_id=appt.id if appt else None,
            care_plan_task_id=task.id if task else None,
            llm_router=llm_router,
            pii_redactor=pii_redactor,
        )
    else:
        log_timeline_event(
            session,
            patient_id=patient.id,
            event_type="call_completed",
            title="Voice call completed",
            description=voice_call.outcome_summary,
            related_entity_type="voice_call",
            related_entity_id=voice_call.id,
        )

    # Even when caller confirmed/rescheduled/rejected an appointment, escalate any reported SOS/worsening symptoms
    if (reported_symptoms or sos_alert) and outcome not in {"requested_help", "needs_human_assistance", "missed"}:
        create_escalation(
            session,
            patient_id=patient.id,
            trigger_type="sos_symptom_alert",
            context_text=f"Patient reported worsening/SOS symptoms before ending call: {symptom_notes or concern_summary or transcript[:500]}",
            default_pending_action="Call patient urgently to assess reported worsening or SOS symptoms.",
            priority="critical" if sos_alert else "high",
            voice_call_id=voice_call.id,
            appointment_id=appt.id if appt else None,
            care_plan_task_id=task.id if task else None,
            llm_router=llm_router,
            pii_redactor=pii_redactor,
        )

    return voice_call


def trigger_immediate_patient_call(
    session: Session,
    *,
    patient: Patient,
    settings: Settings,
    heykoala_client: HeyKoalaClient,
    llm_router: LLMRouter | None = None,
    pii_redactor: PIIRedactor | None = None,
    phone_number: str | None = None,
    call_purpose: str = "follow_up",
    actor_user_id: int | None = None,
) -> tuple[VoiceCall, CallAttempt]:
    """Create and immediately dispatch an English outbound HeyKoala call to a patient."""
    if (patient.status or "").lower() in _STOPPED_PATIENT_STATUSES:
        raise ValueError("Patient is marked as cured/done. Reactivate monitoring before calling.")

    raw_phone = (phone_number or patient.phone or "").replace(" ", "").strip()
    if not raw_phone:
        raise ValueError("Patient has no phone number configured.")

    from dischargeloop.services.discharge_service import get_patient_sos_context

    sos_symptoms, _ = get_patient_sos_context(session, patient.id)
    appt = session.scalars(
        select(Appointment)
        .where(Appointment.patient_id == patient.id, Appointment.status.in_(["pending", "confirmed", "rescheduled"]))
        .order_by(Appointment.scheduled_start.asc())
    ).first()
    task = session.scalars(
        select(CarePlanTask)
        .where(CarePlanTask.patient_id == patient.id, CarePlanTask.status.in_(["upcoming", "scheduled", "confirmed"]))
        .order_by(CarePlanTask.due_at.asc())
    ).first()

    script = build_english_call_script(
        patient=patient,
        recipient_type="patient",
        call_purpose=call_purpose,
        task=task,
        appointment=appt,
        sos_symptoms=sos_symptoms,
    )
    max_retries, _ = get_retry_policy(session, settings)
    now = utcnow()
    voice_call = VoiceCall(
        patient_id=patient.id,
        care_plan_task_id=task.id if task else None,
        appointment_id=appt.id if appt else None,
        recipient_type="patient",
        to_number=raw_phone,
        from_number=settings.heykoala_from_number,
        sip_trunk_id=settings.heykoala_sip_trunk_id,
        call_purpose=call_purpose,
        language="en",
        ai_script=script,
        scheduled_for=now,
        status="queued",
        max_retries=max_retries,
    )
    session.add(voice_call)
    session.flush()

    log_timeline_event(
        session,
        patient_id=patient.id,
        event_type="call_scheduled",
        title=f"Immediate outbound call initiated to {raw_phone}",
        description=f"Triggered manually via Call Now ({call_purpose.replace('_', ' ')}).",
        related_entity_type="voice_call",
        related_entity_id=voice_call.id,
        actor_user_id=actor_user_id,
    )
    session.commit()

    attempt = dispatch_single_call(
        session,
        voice_call=voice_call,
        settings=settings,
        heykoala_client=heykoala_client,
        llm_router=llm_router,
        pii_redactor=pii_redactor,
    )
    return voice_call, attempt


def append_call_event_log(
    session: Session,
    *,
    voice_call: VoiceCall,
    event_payload: dict[str, Any],
) -> None:
    """Append an intermediate HeyKoala lifecycle event into the latest CallAttempt log."""
    latest_attempt = session.scalars(
        select(CallAttempt)
        .where(CallAttempt.voice_call_id == voice_call.id)
        .order_by(CallAttempt.attempt_number.desc())
    ).first()
    if not latest_attempt:
        return
    existing = dict(latest_attempt.raw_payload or {})
    events = list(existing.get("events") or [])
    events.append({"received_at_ist": format_ist(now_ist()), "payload": event_payload})
    existing["events"] = events[-25:]
    latest_attempt.raw_payload = existing


def sync_call_recording_and_transcript(
    session: Session,
    *,
    voice_call: VoiceCall,
    settings: Settings,
    heykoala_client: HeyKoalaClient,
    llm_router: LLMRouter | None = None,
    pii_redactor: PIIRedactor | None = None,
    cloudinary_storage: CloudinaryAudioStorage | None = None,
) -> VoiceCall:
    """Fetch fresh recording & User/Agent transcript from HeyKoala GET /recordings."""
    if not voice_call.room_name:
        raise ValueError("Call has no room_name yet.")

    import requests

    rec = heykoala_client.get_recordings(voice_call.room_name)
    rec_url = rec.get("recording_url")
    tx_url = rec.get("transcript_url")
    raw_tx = ""
    if tx_url and str(tx_url).startswith("http"):
        resp = requests.get(tx_url, timeout=10)
        if resp.ok:
            raw_tx = resp.text.strip()[:20000]

    archived_url = archive_call_recording_safely(
        rec_url,
        voice_call=voice_call,
        settings=settings,
        cloudinary_storage=cloudinary_storage,
    )
    if archived_url:
        voice_call.recording_url = archived_url
    if raw_tx:
        formatted = format_call_transcript(raw_tx)
        if voice_call.status != "completed" or not voice_call.transcript:
            return process_call_outcome(
                session,
                voice_call=voice_call,
                settings=settings,
                transcript=formatted,
                recording_url=archived_url,
                llm_router=llm_router,
                pii_redactor=pii_redactor,
                cloudinary_storage=cloudinary_storage,
            )
        voice_call.transcript = formatted
    return voice_call


def run_scheduler_tick(app) -> dict[str, int]:
    """Execute one scheduler tick: enqueue due calls and process queued jobs."""
    db = app.extensions["db"]
    redis_store: RedisStore = app.extensions["redis_store"]
    settings = app.extensions["settings"]
    heykoala_client = app.extensions["heykoala_client"]
    llm_router = app.extensions["llm_router"]
    pii_redactor = app.extensions["pii_redactor"]

    with db.session_scope() as session:
        enqueued = enqueue_due_calls(session, redis_store=redis_store)
        dispatched = process_call_queue(
            session,
            redis_store=redis_store,
            settings=settings,
            heykoala_client=heykoala_client,
            llm_router=llm_router,
            pii_redactor=pii_redactor,
        )
    return {"enqueued": enqueued, "dispatched": dispatched}


def start_background_scheduler(app) -> BackgroundScheduler | None:
    """Start APScheduler when enabled and webhook endpoint is publicly routable."""
    import os

    settings: Settings = app.extensions["settings"]
    if not settings.enable_scheduler:
        return None
    if _is_local_url(settings.heykoala_webhook_url) and settings.mysql_host not in {"localhost", "127.0.0.1"}:
        if os.getenv("ENABLE_SCHEDULER", "").lower() not in {"1", "true", "yes"}:
            logger.warning(
                "Skipping background APScheduler: HEYKOALA_WEBHOOK_URL points to localhost while using remote DB "
                "(prevents local process from dispatching silent calls without a public webhook)."
            )
            return None
    from apscheduler.schedulers.background import BackgroundScheduler

    scheduler = BackgroundScheduler(daemon=True)
    scheduler.add_job(
        func=lambda: run_scheduler_tick(app),
        trigger="interval",
        seconds=30,
        id="dischargeloop_call_tick",
        replace_existing=True,
        max_instances=1,
    )
    scheduler.start()
    logger.info("APScheduler started (30s interval).")
    return scheduler
