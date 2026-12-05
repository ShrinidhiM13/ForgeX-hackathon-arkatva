"""Appointment slot checking, booking, rescheduling, and cancellation."""

from __future__ import annotations

import secrets
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from dischargeloop.models import Appointment, AppointmentSlot, CarePlanTask, Patient, utcnow
from dischargeloop.services.timeline_service import log_timeline_event
from dischargeloop.timezone import format_ist

VALID_APPOINTMENT_TYPES = ("doctor", "lab_test", "dressing", "home_sample_collection")


def _new_confirmation_code() -> str:
    return f"DL-{secrets.token_hex(3).upper()}"


def find_available_slots(
    session: Session,
    *,
    appointment_type: str | None = None,
    after_dt: datetime | None = None,
    doctor_id: int | None = None,
    limit: int = 10,
) -> list[AppointmentSlot]:
    """Return available future appointment slots matching optional filters."""
    ref_time = after_dt or utcnow()
    stmt = (
        select(AppointmentSlot)
        .where(
            AppointmentSlot.is_available.is_(True),
            AppointmentSlot.slot_start >= ref_time,
            AppointmentSlot.booked_count < AppointmentSlot.capacity,
        )
        .order_by(AppointmentSlot.slot_start.asc())
        .limit(limit)
    )
    if appointment_type:
        stmt = stmt.where(AppointmentSlot.slot_type == appointment_type)
    if doctor_id:
        stmt = stmt.where(AppointmentSlot.provider_id == doctor_id)
    return list(session.scalars(stmt).all())


def _reserve_slot(slot: AppointmentSlot) -> None:
    if not slot.is_available or slot.booked_count >= slot.capacity:
        raise ValueError(f"Slot {slot.id} is no longer available.")
    slot.booked_count += 1
    if slot.booked_count >= slot.capacity:
        slot.is_available = False


def _release_slot(session: Session, slot_id: int | None) -> None:
    if not slot_id:
        return
    slot = session.get(AppointmentSlot, slot_id)
    if slot and slot.booked_count > 0:
        slot.booked_count -= 1
        if slot.booked_count < slot.capacity:
            slot.is_available = True


def book_appointment(
    session: Session,
    *,
    patient_id: int,
    appointment_type: str,
    slot_id: int | None = None,
    scheduled_start: datetime | None = None,
    scheduled_end: datetime | None = None,
    doctor_id: int | None = None,
    location: str | None = None,
    care_plan_task_id: int | None = None,
    booking_source: str = "manual",
    actor_user_id: int | None = None,
    notes: str | None = None,
    status: str = "confirmed",
) -> Appointment:
    """Book an appointment (optionally reserving a slot) and record timeline event."""
    if appointment_type not in VALID_APPOINTMENT_TYPES:
        raise ValueError(f"Unsupported appointment type: {appointment_type}")

    patient = session.get(Patient, patient_id)
    if not patient:
        raise ValueError(f"Patient {patient_id} not found.")

    slot = None
    if slot_id is not None:
        dup_appt = session.scalars(
            select(Appointment).where(
                Appointment.patient_id == patient_id,
                Appointment.slot_id == slot_id,
                Appointment.status.in_(["pending", "confirmed", "rescheduled"]),
            )
        ).first()
        if dup_appt:
            raise ValueError(
                f"Patient already has an active appointment ({dup_appt.confirmation_code}) in slot #{slot_id}."
            )
        slot = session.get(AppointmentSlot, slot_id)
        if not slot:
            raise ValueError(f"Slot {slot_id} not found.")
        _reserve_slot(slot)
        scheduled_start = slot.slot_start
        scheduled_end = slot.slot_end
        doctor_id = doctor_id or slot.provider_id
        location = location or slot.location
    elif scheduled_start is None:
        raise ValueError("Either slot_id or scheduled_start must be provided.")

    if scheduled_end is None:
        scheduled_end = scheduled_start + timedelta(minutes=30)

    appt = Appointment(
        patient_id=patient_id,
        care_plan_task_id=care_plan_task_id,
        slot_id=slot_id,
        appointment_type=appointment_type,
        doctor_id=doctor_id or patient.assigned_doctor_id,
        scheduled_start=scheduled_start,
        scheduled_end=scheduled_end,
        location=location or ("Patient Home" if appointment_type == "home_sample_collection" else "Outpatient Clinic"),
        status=status,
        booking_source=booking_source,
        confirmation_code=_new_confirmation_code(),
        notes=notes,
    )
    session.add(appt)
    session.flush()

    if care_plan_task_id:
        task = session.get(CarePlanTask, care_plan_task_id)
        if task:
            task.status = "confirmed" if status == "confirmed" else "scheduled"

    log_timeline_event(
        session,
        patient_id=patient_id,
        event_type="appointment_booked",
        title=f"{appointment_type.replace('_', ' ').title()} appointment booked ({appt.confirmation_code})",
        description=f"Scheduled for {format_ist(appt.scheduled_start)} at {appt.location} via {booking_source}.",
        related_entity_type="appointment",
        related_entity_id=appt.id,
        actor_user_id=actor_user_id,
        metadata={"confirmation_code": appt.confirmation_code, "source": booking_source},
        occurred_at=utcnow(),
    )
    return appt


def reschedule_appointment(
    session: Session,
    *,
    appointment_id: int,
    new_slot_id: int | None = None,
    new_start: datetime | None = None,
    new_end: datetime | None = None,
    booking_source: str = "manual",
    actor_user_id: int | None = None,
    reason: str | None = None,
) -> Appointment:
    """Reschedule an existing appointment cleanly, updating slot availability and timeline."""
    appt = session.get(Appointment, appointment_id)
    if not appt:
        raise ValueError(f"Appointment {appointment_id} not found.")

    old_start = appt.scheduled_start
    _release_slot(session, appt.slot_id)

    if new_slot_id is not None:
        slot = session.get(AppointmentSlot, new_slot_id)
        if not slot:
            raise ValueError(f"Slot {new_slot_id} not found.")
        _reserve_slot(slot)
        appt.slot_id = slot.id
        appt.scheduled_start = slot.slot_start
        appt.scheduled_end = slot.slot_end
        appt.location = slot.location
        if slot.provider_id:
            appt.doctor_id = slot.provider_id
    elif new_start is not None:
        appt.slot_id = None
        appt.scheduled_start = new_start
        appt.scheduled_end = new_end or (new_start + timedelta(minutes=30))
    else:
        raise ValueError("Either new_slot_id or new_start must be provided.")

    appt.status = "rescheduled"
    appt.booking_source = booking_source
    if reason:
        appt.notes = f"{appt.notes + ' | ' if appt.notes else ''}Rescheduled: {reason}"

    if appt.care_plan_task_id:
        task = session.get(CarePlanTask, appt.care_plan_task_id)
        if task:
            task.due_at = appt.scheduled_start
            task.status = "scheduled"

    log_timeline_event(
        session,
        patient_id=appt.patient_id,
        event_type="appointment_rescheduled",
        title=f"Appointment rescheduled ({appt.confirmation_code})",
        description=(
            f"Moved from {format_ist(old_start)} "
            f"to {format_ist(appt.scheduled_start)} via {booking_source}."
        ),
        related_entity_type="appointment",
        related_entity_id=appt.id,
        actor_user_id=actor_user_id,
        metadata={"confirmation_code": appt.confirmation_code, "reason": reason},
    )
    return appt


def cancel_appointment(
    session: Session,
    *,
    appointment_id: int,
    actor_user_id: int | None = None,
    reason: str | None = None,
) -> Appointment:
    """Cancel an appointment and release its reserved slot."""
    appt = session.get(Appointment, appointment_id)
    if not appt:
        raise ValueError(f"Appointment {appointment_id} not found.")

    _release_slot(session, appt.slot_id)
    appt.status = "cancelled"
    if reason:
        appt.notes = f"{appt.notes + ' | ' if appt.notes else ''}Cancelled: {reason}"

    log_timeline_event(
        session,
        patient_id=appt.patient_id,
        event_type="appointment_cancelled",
        title=f"Appointment cancelled ({appt.confirmation_code})",
        description=reason or "Appointment was cancelled.",
        related_entity_type="appointment",
        related_entity_id=appt.id,
        actor_user_id=actor_user_id,
    )
    return appt
