"""Eager-loaded, Redis-cached read queries for ultra-fast dashboards and patient views."""

from __future__ import annotations

from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session, joinedload, selectinload

from dischargeloop.models import (
    Appointment,
    AppointmentSlot,
    CarePlan,
    CarePlanTask,
    Escalation,
    Patient,
    SystemSetting,
    User,
    VoiceCall,
)
from dischargeloop.services.appointment_service import find_available_slots
from dischargeloop.services.cache_service import get_or_set_cache
from dischargeloop.services.cloudinary_service import is_cloudinary_recording_url
from dischargeloop.services.scheduler_service import get_retry_policy
from dischargeloop.services.timeline_service import get_patient_timeline
from dischargeloop.timezone import format_ist_input


def _iso(dt) -> str | None:
    return dt.isoformat() if dt is not None else None


def _user_ref(u: User | None) -> dict[str, Any] | None:
    if not u:
        return None
    return {"id": u.id, "full_name": u.full_name, "role": u.role, "email": u.email}


def serialize_patient(p: Patient, include_caregivers: bool = False) -> dict[str, Any]:
    data = {
        "id": p.id,
        "mrn": p.mrn,
        "full_name": p.full_name,
        "phone": p.phone,
        "email": p.email,
        "gender": p.gender,
        "primary_diagnosis": p.primary_diagnosis,
        "discharge_date": _iso(p.discharge_date),
        "assigned_doctor_id": p.assigned_doctor_id,
        "assigned_nurse_id": p.assigned_nurse_id,
        "assigned_doctor": _user_ref(p.assigned_doctor),
        "assigned_nurse": _user_ref(p.assigned_nurse),
        "status": p.status,
    }
    if include_caregivers:
        data["caregivers"] = [
            {
                "id": cg.id,
                "full_name": cg.full_name,
                "relationship_label": cg.relationship_label,
                "phone": cg.phone,
                "email": cg.email,
                "is_primary": cg.is_primary,
                "preferred_for_calls": cg.preferred_for_calls,
            }
            for cg in p.caregivers
        ]
    return data


def serialize_call(c: VoiceCall, include_attempts: bool = True) -> dict[str, Any]:
    sorted_attempts = sorted(c.attempts, key=lambda x: x.attempt_number, reverse=True)
    duration_seconds = next(
        (a.duration_seconds for a in sorted_attempts if a.duration_seconds is not None),
        None,
    )
    is_cloudinary = is_cloudinary_recording_url(c.recording_url)
    playback_url = f"/calls/{c.id}/audio" if is_cloudinary else c.recording_url
    recording_storage = "cloudinary" if is_cloudinary else ("external" if c.recording_url else None)
    data: dict[str, Any] = {
        "id": c.id,
        "patient_id": c.patient_id,
        "patient": {
            "id": c.patient.id,
            "full_name": c.patient.full_name,
            "assigned_doctor_id": c.patient.assigned_doctor_id,
            "assigned_nurse_id": c.patient.assigned_nurse_id,
        } if c.patient else None,
        "recipient_type": c.recipient_type,
        "to_number": c.to_number,
        "call_purpose": c.call_purpose,
        "direction": "inbound" if c.call_purpose == "inbound_check_in" else "outbound",
        "scheduled_for": _iso(c.scheduled_for),
        "scheduled_for_input": format_ist_input(c.scheduled_for),
        "next_retry_at": _iso(c.next_retry_at),
        "ai_script": c.ai_script,
        "created_at": _iso(c.created_at),
        "status": c.status,
        "attempt_count": c.attempt_count,
        "max_retries": c.max_retries,
        "room_name": c.room_name,
        "sip_call_id": c.sip_call_id,
        "duration_seconds": duration_seconds,
        "outcome": c.outcome,
        "outcome_summary": c.outcome_summary,
        "transcript": c.transcript,
        "recording_url": c.recording_url,
        "playback_url": playback_url,
        "recording_storage": recording_storage,
        "completed_at": _iso(c.completed_at),
    }
    if include_attempts:
        attempts_list = []
        for a in sorted_attempts:
            raw_events = (a.raw_payload or {}).get("events", [])
            norm_events = []
            for ev in raw_events:
                if isinstance(ev, dict) and "payload" in ev:
                    pl = ev.get("payload") or {}
                    norm_events.append(
                        {
                            "received_at_ist": ev.get("received_at_ist"),
                            "event": pl.get("event_type") or pl.get("event") or pl.get("type") or "webhook_event",
                            "status": pl.get("status") or pl.get("call_status"),
                            "duration_seconds": pl.get("call_duration_seconds") or pl.get("duration_seconds"),
                        }
                    )
                elif isinstance(ev, dict):
                    norm_events.append(ev)
            attempts_list.append(
                {
                    "attempt_number": a.attempt_number,
                    "room_name": a.room_name,
                    "sip_call_id": a.sip_call_id,
                    "status": a.status,
                    "duration_seconds": a.duration_seconds,
                    "outcome": a.outcome,
                    "error_message": a.error_message,
                    "events": norm_events,
                    "started_at": _iso(a.started_at),
                    "ended_at": _iso(a.ended_at),
                }
            )
        data["attempts"] = attempts_list
    return data


def serialize_escalation(e: Escalation) -> dict[str, Any]:
    return {
        "id": e.id,
        "patient_id": e.patient_id,
        "patient": {"id": e.patient.id, "full_name": e.patient.full_name} if e.patient else None,
        "assigned_nurse_id": e.assigned_nurse_id,
        "trigger_type": e.trigger_type,
        "priority": e.priority,
        "ai_summary": e.ai_summary,
        "pending_action": e.pending_action,
        "status": e.status,
        "resolution_notes": e.resolution_notes,
        "created_at": _iso(e.created_at),
    }


def serialize_appointment(a: Appointment) -> dict[str, Any]:
    return {
        "id": a.id,
        "patient_id": a.patient_id,
        "patient": {"id": a.patient.id, "full_name": a.patient.full_name} if a.patient else None,
        "appointment_type": a.appointment_type,
        "scheduled_start": _iso(a.scheduled_start),
        "scheduled_end": _iso(a.scheduled_end),
        "location": a.location,
        "status": a.status,
        "booking_source": a.booking_source,
        "confirmation_code": a.confirmation_code,
    }


def load_admin_dashboard_data(db: Session, settings) -> dict[str, Any]:
    def _fetch() -> dict[str, Any]:
        # Single aggregate query instead of 8 sequential COUNT(*) round-trips
        row = db.execute(
            select(
                select(func.count(Patient.id)).scalar_subquery().label("patients"),
                select(func.count(User.id)).where(User.role == "doctor", User.is_active.is_(True)).scalar_subquery().label("doctors"),
                select(func.count(User.id)).where(User.role == "nurse", User.is_active.is_(True)).scalar_subquery().label("nurses"),
                select(func.count(CarePlan.id)).scalar_subquery().label("care_plans"),
                select(func.count(Appointment.id)).scalar_subquery().label("appointments"),
                select(func.count(VoiceCall.id)).scalar_subquery().label("voice_calls"),
                select(func.count(Escalation.id)).where(Escalation.status != "resolved").scalar_subquery().label("open_escalations"),
                select(func.count(AppointmentSlot.id)).where(AppointmentSlot.is_available.is_(True)).scalar_subquery().label("available_slots"),
            )
        ).one()
        metrics = dict(row._mapping)
        max_retries, retry_interval = get_retry_policy(db, settings)
        staff = [
            {
                "id": u.id,
                "full_name": u.full_name,
                "email": u.email,
                "role": u.role,
                "department": u.department,
                "is_active": u.is_active,
            }
            for u in db.scalars(select(User).order_by(User.role.asc(), User.full_name.asc())).all()
        ]
        slots = [s.to_dict() for s in db.scalars(select(AppointmentSlot).order_by(AppointmentSlot.slot_start.asc()).limit(15)).all()]
        inbound_rows = {
            r.setting_key: r.setting_value
            for r in db.scalars(
                select(SystemSetting).where(SystemSetting.setting_key.like("heykoala_inbound_%"))
            ).all()
        }
        inbound_config = {
            "phone_number": inbound_rows.get("heykoala_inbound_phone") or settings.heykoala_from_number,
            "provider": inbound_rows.get("heykoala_inbound_provider") or "plivo",
            "webhook_url": inbound_rows.get("heykoala_inbound_webhook_url") or settings.heykoala_webhook_url,
            "sip_trunk_id": inbound_rows.get("heykoala_inbound_sip_trunk_id") or "",
            "dispatch_rule_id": inbound_rows.get("heykoala_inbound_dispatch_rule_id") or "",
            "noise_cancellation": inbound_rows.get("heykoala_inbound_noise_cancellation", "true") == "true",
        }
        return {
            "metrics": metrics,
            "staff": staff,
            "slots": slots,
            "max_retries": max_retries,
            "retry_interval": retry_interval,
            "inbound_config": inbound_config,
        }

    return get_or_set_cache("cache:dash:admin", 180, _fetch)


def load_doctor_dashboard_data(db: Session, user_id: int, role: str) -> dict[str, Any]:
    cache_key = f"cache:dash:doctor:{user_id}" if role == "doctor" else "cache:dash:doctor:all"

    def _fetch() -> dict[str, Any]:
        p_stmt = (
            select(Patient)
            .options(joinedload(Patient.assigned_doctor), joinedload(Patient.assigned_nurse))
            .order_by(Patient.updated_at.desc())
        )
        if role == "doctor":
            p_stmt = p_stmt.where((Patient.assigned_doctor_id == user_id) | (Patient.assigned_doctor_id.is_(None)))
        patients = list(db.scalars(p_stmt).unique().all())
        patient_ids = [p.id for p in patients]

        draft_plans: list[dict[str, Any]] = []
        appointments: list[dict[str, Any]] = []
        if patient_ids:
            plans = list(
                db.scalars(
                    select(CarePlan)
                    .options(joinedload(CarePlan.patient), joinedload(CarePlan.tasks))
                    .where(CarePlan.patient_id.in_(patient_ids), CarePlan.status == "draft")
                    .order_by(CarePlan.created_at.desc())
                ).unique().all()
            )
            draft_plans = [
                {
                    "id": cp.id,
                    "title": cp.title,
                    "patient": {"id": cp.patient.id, "full_name": cp.patient.full_name},
                    "tasks": [{"id": t.id} for t in cp.tasks],
                }
                for cp in plans
            ]
            appts = list(
                db.scalars(
                    select(Appointment)
                    .options(joinedload(Appointment.patient))
                    .where(Appointment.patient_id.in_(patient_ids))
                    .order_by(Appointment.scheduled_start.asc())
                    .limit(12)
                ).all()
            )
            appointments = [serialize_appointment(a) for a in appts]

        return {
            "patients": [serialize_patient(p) for p in patients],
            "draft_plans": draft_plans,
            "appointments": appointments,
        }

    return get_or_set_cache(cache_key, 180, _fetch)


def load_nurse_dashboard_data(db: Session, user_id: int, role: str) -> dict[str, Any]:
    cache_key = f"cache:dash:nurse:{user_id}" if role == "nurse" else "cache:dash:nurse:all"

    def _fetch() -> dict[str, Any]:
        p_stmt = (
            select(Patient)
            .options(joinedload(Patient.assigned_doctor), joinedload(Patient.assigned_nurse))
            .order_by(Patient.status.desc(), Patient.updated_at.desc())
        )
        if role == "nurse":
            p_stmt = p_stmt.where((Patient.assigned_nurse_id == user_id) | (Patient.assigned_nurse_id.is_(None)))
        patients = list(db.scalars(p_stmt).unique().all())
        patient_ids = [p.id for p in patients]

        missed_tasks, upcoming_tasks, failed_calls, recent_transcripts, escalations = [], [], [], [], []
        if patient_ids:
            all_tasks = list(
                db.scalars(
                    select(CarePlanTask)
                    .options(joinedload(CarePlanTask.patient))
                    .where(
                        CarePlanTask.patient_id.in_(patient_ids),
                        (CarePlanTask.status == "missed")
                        | ((CarePlanTask.approval_status == "approved") & (CarePlanTask.status.in_(["upcoming", "scheduled", "confirmed"]))),
                    )
                    .order_by(CarePlanTask.due_at.asc())
                    .limit(40)
                ).all()
            )
            for t in all_tasks:
                t_dict = {
                    "id": t.id,
                    "task_type": t.task_type,
                    "title": t.title,
                    "due_at": _iso(t.due_at),
                    "status": t.status,
                    "patient": {"id": t.patient.id, "full_name": t.patient.full_name},
                }
                if t.status == "missed":
                    missed_tasks.append(t_dict)
                else:
                    upcoming_tasks.append(t_dict)

            calls = list(
                db.scalars(
                    select(VoiceCall)
                    .options(joinedload(VoiceCall.patient), joinedload(VoiceCall.attempts))
                    .where(VoiceCall.patient_id.in_(patient_ids))
                    .order_by(VoiceCall.updated_at.desc())
                    .limit(20)
                ).unique().all()
            )
            for c in calls:
                cd = serialize_call(c, include_attempts=False)
                if c.status in {"retry_scheduled", "exhausted", "failed"}:
                    failed_calls.append(cd)
                if c.transcript:
                    recent_transcripts.append(cd)

            escs = list(
                db.scalars(
                    select(Escalation)
                    .options(joinedload(Escalation.patient))
                    .where(Escalation.patient_id.in_(patient_ids))
                    .order_by(Escalation.status.asc(), Escalation.created_at.desc())
                ).all()
            )
            escalations = [serialize_escalation(e) for e in escs]

        nurses = [
            {"id": n.id, "full_name": n.full_name}
            for n in db.scalars(select(User).where(User.role == "nurse", User.is_active.is_(True))).all()
        ]
        return {
            "patients": [serialize_patient(p) for p in patients],
            "missed_tasks": missed_tasks,
            "upcoming_tasks": upcoming_tasks,
            "failed_calls": failed_calls,
            "recent_transcripts": recent_transcripts,
            "escalations": escalations,
            "nurses": nurses,
        }

    return get_or_set_cache(cache_key, 180, _fetch)


def load_patient_detail_data(db: Session, patient_id: int) -> dict[str, Any] | None:
    def _fetch() -> dict[str, Any] | None:
        patient = db.scalars(
            select(Patient)
            .options(
                joinedload(Patient.assigned_doctor),
                joinedload(Patient.assigned_nurse),
                joinedload(Patient.caregivers),
            )
            .where(Patient.id == patient_id)
        ).unique().first()
        if not patient:
            return None

        plans = list(
            db.scalars(
                select(CarePlan)
                .options(joinedload(CarePlan.tasks))
                .where(CarePlan.patient_id == patient_id)
                .order_by(CarePlan.created_at.desc())
            ).unique().all()
        )
        care_plans = [
            {
                "id": cp.id,
                "title": cp.title,
                "status": cp.status,
                "summary": cp.summary,
                "tasks": [
                    {
                        "id": t.id,
                        "task_type": t.task_type,
                        "title": t.title,
                        "due_at": _iso(t.due_at),
                        "status": t.status,
                    }
                    for t in sorted(cp.tasks, key=lambda x: x.due_at)
                ],
            }
            for cp in plans
        ]
        appts = list(
            db.scalars(
                select(Appointment)
                .options(joinedload(Appointment.patient))
                .where(Appointment.patient_id == patient_id)
                .order_by(Appointment.scheduled_start.asc())
            ).all()
        )
        calls = list(
            db.scalars(
                select(VoiceCall)
                .options(joinedload(VoiceCall.patient), joinedload(VoiceCall.attempts))
                .where(VoiceCall.patient_id == patient_id)
                .order_by(VoiceCall.scheduled_for.desc())
            ).unique().all()
        )
        escs = list(
            db.scalars(
                select(Escalation)
                .options(joinedload(Escalation.patient))
                .where(Escalation.patient_id == patient_id)
                .order_by(Escalation.created_at.desc())
            ).all()
        )
        timeline = [
            {
                "id": ev.id,
                "event_type": ev.event_type,
                "title": ev.title,
                "description": ev.description,
                "occurred_at": _iso(ev.occurred_at),
            }
            for ev in get_patient_timeline(db, patient_id=patient_id, limit=150)
        ]
        slots = [s.to_dict() for s in find_available_slots(db, limit=15)]

        return {
            "patient": serialize_patient(patient, include_caregivers=True),
            "care_plans": care_plans,
            "appointments": [serialize_appointment(a) for a in appts],
            "calls": [serialize_call(c, include_attempts=True) for c in calls],
            "escalations": [serialize_escalation(e) for e in escs],
            "timeline": timeline,
            "slots": slots,
        }

    return get_or_set_cache(f"cache:patient:detail:{patient_id}", 180, _fetch)
