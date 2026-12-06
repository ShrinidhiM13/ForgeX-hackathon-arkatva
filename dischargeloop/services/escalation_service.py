"""Nurse escalation creation, AI summarization, assignment, and resolution."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from dischargeloop.models import Escalation, Patient, utcnow
from dischargeloop.services.cache_service import invalidate_patient_cache
from dischargeloop.services.llm_router import LLMRouter
from dischargeloop.services.pii_redactor import PIIRedactor
from dischargeloop.services.timeline_service import log_timeline_event


def create_escalation(
    session: Session,
    *,
    patient_id: int,
    trigger_type: str,
    context_text: str,
    default_pending_action: str,
    priority: str = "high",
    voice_call_id: int | None = None,
    appointment_id: int | None = None,
    care_plan_task_id: int | None = None,
    llm_router: LLMRouter | None = None,
    pii_redactor: PIIRedactor | None = None,
    actor_user_id: int | None = None,
) -> Escalation:
    """Create a nurse escalation idempotently with optional AI concern summary."""
    existing_stmt = select(Escalation).where(
        Escalation.patient_id == patient_id,
        Escalation.trigger_type == trigger_type,
        Escalation.status.in_(["open", "in_progress"]),
    )
    if voice_call_id is not None:
        existing_stmt = existing_stmt.where(Escalation.voice_call_id == voice_call_id)
    if care_plan_task_id is not None:
        existing_stmt = existing_stmt.where(Escalation.care_plan_task_id == care_plan_task_id)
    existing = session.scalars(existing_stmt).first()
    if existing:
        return existing

    patient = session.get(Patient, patient_id)
    if not patient:
        raise ValueError(f"Patient {patient_id} not found.")

    ai_summary = context_text.strip() or f"Patient requires nurse follow-up ({trigger_type})."
    pending_action = default_pending_action
    resolved_priority = priority

    if llm_router is not None and pii_redactor is not None:
        try:
            from dischargeloop.services.workflows import build_escalation_summary_graph

            graph = build_escalation_summary_graph(pii_redactor, llm_router)
            res = graph.invoke(
                {
                    "trigger_type": trigger_type,
                    "context_text": context_text,
                    "known_entities": {
                        "name": patient.full_name,
                        "phone": patient.phone,
                        "mrn": patient.mrn,
                    },
                }
            )
            ai_summary = res.get("ai_summary") or ai_summary
            pending_action = res.get("pending_action") or pending_action
            if resolved_priority != "critical":
                resolved_priority = res.get("priority") or resolved_priority
        except Exception:
            # Never block critical nurse alerting if external LLM call fails
            pass

    escalation = Escalation(
        patient_id=patient_id,
        assigned_nurse_id=patient.assigned_nurse_id,
        voice_call_id=voice_call_id,
        appointment_id=appointment_id,
        care_plan_task_id=care_plan_task_id,
        trigger_type=trigger_type,
        priority=resolved_priority,
        ai_summary=ai_summary,
        pending_action=pending_action,
        status="open",
    )
    session.add(escalation)
    session.flush()

    patient.status = "escalated"

    log_timeline_event(
        session,
        patient_id=patient_id,
        event_type="escalation_created",
        title=f"Nurse escalation created ({trigger_type.replace('_', ' ')})",
        description=ai_summary,
        related_entity_type="escalation",
        related_entity_id=escalation.id,
        actor_user_id=actor_user_id,
        metadata={"priority": resolved_priority, "pending_action": pending_action},
    )
    invalidate_patient_cache(
        patient_id,
        doctor_id=patient.assigned_doctor_id,
        nurse_id=patient.assigned_nurse_id,
    )
    return escalation


def update_escalation(
    session: Session,
    *,
    escalation_id: int,
    status: str | None = None,
    assigned_nurse_id: int | None = None,
    resolution_notes: str | None = None,
    actor_user_id: int | None = None,
) -> Escalation:
    """Assign, update, or resolve an escalation and log timeline updates."""
    escalation = session.get(Escalation, escalation_id)
    if not escalation:
        raise ValueError(f"Escalation {escalation_id} not found.")

    if assigned_nurse_id is not None:
        escalation.assigned_nurse_id = assigned_nurse_id
    if resolution_notes is not None:
        escalation.resolution_notes = resolution_notes
    if status is not None:
        if status not in {"open", "in_progress", "resolved"}:
            raise ValueError(f"Invalid escalation status: {status}")
        escalation.status = status
        if status == "resolved":
            escalation.resolved_by = actor_user_id
            escalation.resolved_at = utcnow()
            # Restore patient status to active if no other open escalations remain
            other_open = session.scalars(
                select(Escalation).where(
                    Escalation.patient_id == escalation.patient_id,
                    Escalation.id != escalation.id,
                    Escalation.status.in_(["open", "in_progress"]),
                )
            ).first()
            patient = session.get(Patient, escalation.patient_id)
            if patient and not other_open and patient.status == "escalated":
                patient.status = "active"

            log_timeline_event(
                session,
                patient_id=escalation.patient_id,
                event_type="escalation_resolved",
                title="Nurse escalation resolved",
                description=resolution_notes or "Resolved by nursing team.",
                related_entity_type="escalation",
                related_entity_id=escalation.id,
                actor_user_id=actor_user_id,
            )
    patient_obj = session.get(Patient, escalation.patient_id)
    invalidate_patient_cache(
        escalation.patient_id,
        doctor_id=patient_obj.assigned_doctor_id if patient_obj else None,
        nurse_id=patient_obj.assigned_nurse_id if patient_obj else None,
    )
    return escalation
