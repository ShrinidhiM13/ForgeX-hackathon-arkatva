"""Tests for discharge approval, deduplicated call scheduling, Redis queue, retries, and escalations."""

from __future__ import annotations

from sqlalchemy import select

from dischargeloop.models import CarePlan, Escalation, Patient, VoiceCall, utcnow
from dischargeloop.services.discharge_service import approve_care_plan, create_discharge_and_generate_plan
from dischargeloop.services.escalation_service import update_escalation
from dischargeloop.services.scheduler_service import (
    enqueue_due_calls,
    process_call_outcome,
    process_call_queue,
    schedule_calls_for_care_plan,
)


def test_discharge_to_schedule_dedupe_retry_and_escalation(test_context):
    app = test_context["app"]
    db = test_context["db"]
    redis_store = test_context["redis"]
    koala = test_context["koala"]
    settings = app.extensions["settings"]
    pii = app.extensions["pii_redactor"]
    router = app.extensions["llm_router"]

    with db.session_scope() as s:
        patient = s.scalars(select(Patient)).first()
        _, plan = create_discharge_and_generate_plan(
            s,
            patient_id=patient.id,
            author_id=patient.assigned_doctor_id,
            settings=settings,
            pii_redactor=pii,
            llm_router=router,
            source_type="form",
            raw_text="Discharge instructions: wound dressing day 2, CBC lab day 4, surgeon visit day 7.",
        )
        plan_id = plan.id

        approved_plan, calls = approve_care_plan(
            s,
            care_plan_id=plan_id,
            approver_id=patient.assigned_doctor_id,
            settings=settings,
            redis_store=redis_store,
        )
        assert approved_plan.status == "approved"
        assert len(calls) == 3

        # Re-running smart call scheduler must NOT duplicate reminders
        dup_calls = schedule_calls_for_care_plan(
            s,
            care_plan_id=plan_id,
            settings=settings,
            redis_store=redis_store,
        )
        assert dup_calls == []

        # Make first call due now, enqueue to Redis app:queue:voice_calls, and dispatch via mocked HeyKoala
        first_call = calls[0]
        first_call.scheduled_for = utcnow()
        s.flush()
        assert enqueue_due_calls(s, redis_store=redis_store) == 1
        assert redis_store.queue_length("app:queue:voice_calls") == 1
        assert process_call_queue(s, redis_store=redis_store, settings=settings, heykoala_client=koala) == 1
        assert len(koala.calls) == 1
        assert first_call.status == "in_progress"
        assert first_call.attempt_count == 1

        # Simulate missed/unanswered attempt #1 -> should schedule retry (max_retries=2)
        process_call_outcome(
            s,
            voice_call=first_call,
            settings=settings,
            explicit_outcome="missed",
            llm_router=router,
            pii_redactor=pii,
        )
        assert first_call.status == "retry_scheduled"
        assert first_call.next_retry_at is not None

        # Simulate retry attempt #2 failing -> exhausted & creates nurse escalation
        first_call.next_retry_at = utcnow()
        s.flush()
        assert enqueue_due_calls(s, redis_store=redis_store) == 1
        assert process_call_queue(s, redis_store=redis_store, settings=settings, heykoala_client=koala) == 1
        process_call_outcome(
            s,
            voice_call=first_call,
            settings=settings,
            explicit_outcome="missed",
            llm_router=router,
            pii_redactor=pii,
        )
        assert first_call.status == "exhausted"

        esc = s.scalars(select(Escalation).where(Escalation.voice_call_id == first_call.id)).first()
        assert esc is not None
        assert esc.trigger_type == "repeated_failed_calls"
        assert esc.status == "open"
        assert s.get(Patient, patient.id).status == "escalated"

        # Nurse resolves escalation -> patient returns to active
        update_escalation(
            s,
            escalation_id=esc.id,
            status="resolved",
            resolution_notes="Spoke to caregiver and confirmed dressing visit.",
            actor_user_id=patient.assigned_nurse_id,
        )
        assert esc.status == "resolved"
        assert s.get(Patient, patient.id).status == "active"
